# Architecture

## System overview

```mermaid
flowchart TB
    U[User] --> IF["Interface<br/>CLI (Phase 0-5) + local page (Phase 6, built)"]
    IF --> AG["Agent graph (LangGraph, P4)<br/>model → prepare → approve → act"]
    AG <--> LLM["LLM gateway<br/>OpenAI-compatible client → Groq"]
    AG <--> ST[("Saved task state<br/>data/tasks/&lt;id&gt;/tasks.db, untrusted")]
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
    RUN --> WS["Web search (P9b)<br/>Tavily, only with a key"]
    DT --> WIN["Windows adapter (primary, P1b)<br/>UIA + mss + SendInput"]
    DT -.-> GN["GNOME/Wayland adapter (P1c)<br/>xdg-portal + AT-SPI"]
    VER -->|Observation| AG
```

**The core idea:** the LLM is a *text-to-intent function*. It never touches the OS. It emits a structured request ("call `fs.move` with these args"). Everything inside the trusted box is plain Python that can be unit-tested without any LLM, and it must stay safe even if the model is manipulated.

## Component responsibilities

| Component | Owns | Does NOT own |
|---|---|---|
| Interface (CLI → API/UI) | Taking requests, showing progress, collecting approvals, Stop | Decision logic |
| Agent graph | Conversation/state, asking the LLM for the next step, routing, limits, deciding "done", pausing for the owner's answer, saving and resuming | Validation, permissions, execution |
| LLM gateway | Calling the model, retries on 429/5xx, structured output parsing, token accounting | Knowing what tools do |
| Tool registry | `name → (description, Args model, risk tier, function)`; JSON schemas for the LLM | Permission decisions |
| Executor | The one way to run a tool: validate → policy → approve → run → verify → audit; in two halves (`prepare`, `commit`) so a caller can pause between them | Choosing which tool |
| Policy engine | Pure `(tool, args, context) → ALLOW / ASK / DENY` + reason | LLM calls (never) |
| Approval channel | Showing the exact operation to the human; timeout = deny | — |
| Tools | Doing one thing, returning a typed `Observation`, verifying post-conditions | Security policy |
| Platform adapters | Hiding Windows vs GNOME/Wayland differences behind one interface | — |
| Storage | SQLite: audit (`ghost.db`), saved tasks (one folder per task, `data/tasks/<id>/tasks.db`, and the host's list `data/tasks/index.db`), memory (`memory.db`, Phase 7). Files: screenshots | — |
| Memory (`memory.py`, `tools/memory.py`) | The owner's approved preferences and the history of finished tasks; secure deletion | Any permission: the policy never reads it (D51) |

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

### The loop's rules (built in Phase 3, run by the graph since Phase 4)
The rules below are unchanged; since Phase 4 `ghost do "<task>"` runs them as the nodes of the graph described in the next section (`agent/graph.py`, with the rules' data and report in `agent/record.py`). As the Phase 3 loop it was about 210 lines of plain Python:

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
- **Stopping**: `Observation.denied_by` tells `policy`, `user` or `timeout`. A timeout (or no console) ends the task; asking again for an action the user denied ends it, and so do 3 denials in total; three identical calls (the count of the read calls starts again once a call of risk R2 or higher has run or may have run: looking again after a change is no repeat, D24), three failures in a row, or any limit ends it as *unfinished*. An unexpected exception inside the loop also ends it as *unfinished* with the record intact. The time limit is checked between model calls, so a slow request (the SDK's retries included) can overrun it. The loop only does bookkeeping: it grants nothing.
- **Honest completion**: after the model's summary Ghost prints its own record (every call with its status, `verified` and audit id, including denied and not-checked ones, and how many operations were approved). Ghost does not compare it with the model's summary: the summary is printed with a `  | ` marker beside it, and a note appears only when a `done` task had a failed or denied action.
- **The gateway** (`llm.py`) sends redacted messages to the configured `https` endpoint with the key from settings only; the SDK's retry handles 429, 5xx and connection errors and honours `retry-after`.

### The graph (Phase 4, built)

```
START -> model -> prepare -> approve -> act -> (next call of the same reply, or model) ... -> END
            \-> finish / limits / text-only reply -> END or model
```

| Node | Does | If the process dies here |
|---|---|---|
| `model` | checks the limits, sends one request (waiting in slices of 0.1 s, so Stop does not wait for a slow answer) | the request is sent again; nothing happened on the computer |
| `prepare` | `Executor.prepare`: validate, policy; a denied or invalid call ends here, with its audit row. Otherwise the call is *held* in the executor's memory and the record gets an `interrupted` placeholder | runs again; it changes nothing |
| `approve` | `interrupt()`: pauses. The driver asks the owner in this process and keeps the answer in the executor | the owner is asked again |
| `act` | `Executor.commit`: policy again, the answer's hash, audit `started`, run, verify, audit | decided from the audit log (below) |

- **The saved state is plain data and not trusted** (`data/tasks/<id>/tasks.db`: LangGraph's own tables for the state; the list for `ghost tasks` is the host's own `data/tasks/index.db`, `ghost_tasks` table, written with a serializer that allows no pickle and no stored type but its own pause marker; every field is checked again when loaded). Whatever it says, an action runs only if the executor of the *running* process held it, with an answer given in that process, once. A token or a "yes" read from the file finds nothing: the call is prepared and asked again (D33).
- **The report never depends on clean-up.** `_Run` keeps the last state a node returned; the result is built from it before the task is saved or deleted, and each clean-up step (save, delete, close, release the lock, a second Ctrl+C) is allowed to fail without losing it. If deleting fails, the owner is told to run `ghost forget <id>`. A resume is refused if the audit log knows of a call more than one ahead of the saved record (an old copy of `tasks.db`).
- **A crash during `act`** is read from the audit row (`task_id`, `call_id`): none, it did not start, ask again; `started`, or approved and then `cancelled`, it may have run, so it is *not repeated* and the model is told "unknown, look first" (D34); finished, the recorded status is used; a read that needs no prompt is simply repeated; a prompt that was cut off or not answered is asked again; a denial the owner gave is counted. **The audit log wins over the saved state:** the same lookup is made before every call is prepared (not only in `act`), because the saved state can be older than the log (an old copy of `tasks.db`, or a step that was not saved); the model's current call is then not run but answered with what the log says about the earlier call that has its number. Steps are saved with `durability="sync"`, so the step before `act` is on disk before `act` runs.
- **Resume** (`resume_task`): read and validate the state, refuse another provider or model, rebuild the private-read mark (D29) from the state *and* the audit log, rebuild the system prompt from today's settings, continue. Counters, denials and the repeat memory come back, so a resume is no way round a limit. Approved sites and the browser do not come back.
- **One task, one process:** an exclusive lock file per task (`data/locks`), released by the operating system even if the process is killed.
- **Stop:** Ctrl+C and Ctrl+Alt+End (`platform.StopHotkey`, `RegisterHotKey` on a thread of its own) set the same cancel flag.
- **LangGraph is contained:** only `agent/graph.py` imports it, after removing every `LANGSMITH_*`/`LANGCHAIN_*`/`LANGGRAPH_*` variable (tracing off, D32). The steps run on the calling thread, so a Playwright page opened in one step works in the next and Ctrl+C arrives.

### Failure handling: three levels
1. **Transient** (429/5xx, timeouts): retried with backoff inside the gateway or tool. The model never sees them.
2. **Bad call** (invalid args, path denied, not found): returned to the model as an observation, and it re-plans. Validation error text lets it self-repair.
3. **Stuck** (repeated failures, step/time/token limit): stop, report failure honestly and ask the user.

### Completion and cancellation
The model ends a task with `finish(outcome, summary, evidence)` (a loop-level tool, not a registry tool). It is accepted only if the evidence cites audit ids of calls of this task that succeeded and did not fail their own verification (`verified: null` is accepted; `done` with no evidence is an answer only). A `CancelToken` is checked between steps and inside long tools (Ctrl+C and the Ctrl+Alt+End Stop key since Phase 4, a Stop button in Phase 6).

## Model strategy

| Role | Model (env var) | Notes |
|---|---|---|
| Reasoning + tool calling | `openai/gpt-oss-120b` (`GHOST_AGENT_MODEL`) | Groq Production. Text only |
| Vision | `qwen/qwen3.8-27b` (`GHOST_VISION_MODEL`) | Groq **Preview**; max 3 images/request |

Vision is a *tool* (`desktop.describe`, `desktop.find`; Phase 5, built) that returns text to the reasoning model, so there is one decision-maker. For clicking, elements come from the accessibility tree (UIA / AT-SPI), and the vision model picks a numbered mark ("Set-of-Mark") instead of guessing raw pixel coordinates.

## The browser (Phase 2, built)

```mermaid
flowchart LR
    AG[Agent loop] -->|browser.open / follow_link / read / fill / click| EX[Executor]
    EX --> POL["Policy: address rules, approved sites,<br/>field rules, D29 flag"]
    POL -->|ask: site first, exact text| APR[Owner]
    EX --> T["tools/browser/tools.py<br/>(re-checks just before acting)"]
    T --> S["session.py: Playwright + Chromium<br/>fresh empty profile, sandbox on"]
    S -->|"every document request of the window: allowed?"| G["navigation guard (D39)<br/>Fetch.requestPaused + security/browser.py"]
    S -->|"all traffic: CONNECT host:443"| P["proxy.py (in Ghost)<br/>resolve once, public addresses only"]
    P --> NET[Internet]
```

- **Where the rules live.** `security/browser.py` holds the pure rules: what an address may look like (`https` only, ASCII host, no user name, no IP address, port 443), which site is "approved", which fields are never filled, and how a target is described for the prompt (the *identity lines*). `security/policy.py` calls them for every caller; the executor decides again after the owner answers and the tool compares the identity a third time just before acting. The identity lines are what the prompt shows, what the approval hash covers, and what is compared, so those three are one text. What they cannot cover: a page can still change the form or the target *during the click itself* (an `onmousedown` handler), after the last comparison.
- **Approved sites and the private-data flag (D27, D29).** `WebState` (in `tools/browser/__init__.py`) is held by the executor: the session, the approved hosts and the D29 flag, all reset by `Executor.end_task()` at the start and end of every task. Reading a page needs no prompt, but only if the live page's host is approved; after any non-browser R1 read the policy denies every browser tool except reading the page that is already open.
- **Network (D28).** `proxy.py` listens on `127.0.0.1`, speaks only `CONNECT host:443`, resolves the name once, refuses it if any answer is not a public address (IPv4-in-IPv6 forms judged by the IPv4 address inside) and connects to the checked address. Chromium is told to do no name lookups of its own (`--host-resolver-rules`), no QUIC, no WebRTC around the proxy.
- **Playwright only in `session.py`** and only imported when a browser tool first needs a browser (`GHOST_BROWSER=false` never imports it). Element facts (type, label, link, form) come from a probe installed before the page's scripts run, not from the page-text snapshot, because a snapshot invalidates element references and shows password values. For a click the probe describes **the element that reacts** (the nearest button, field, link, summary or the control of a label, through shadow roots and slots), and refuses anything a click on it could land on that the prompt does not describe: another button, field, link, frame, plug-in or image map inside the nearest button or link around it (slotted elements included), a button or field above it, or a closed shadow root in the way (those the page's API hides, such as `<template shadowrootmode="closed">`, are found by asking the browser through its debugging protocol, for the click's own area and ancestors only, and every probe answer is confirmed by a console message that only the probe can send); names, values and labels are never cut silently (true lengths, refusal beyond a limit); a button of type `button`/`reset`, a component button or a `div` button that sits in a form names that form (a target Ghost does not open is shown there, not refused), and fields the browser does not send (disabled, or built-in and nameless) are not listed; a custom form element is listed even without a name, an element's kind comes from its local name and namespace (not `tagName`: that is lower case on XHTML pages), attributes are read in no namespace, and an image button adds a click-position line. The address of a frame is the browser's (`owner_frame().url`), never the page's; blank frames are refused. The probe's answer is a string built without prototypes by saved functions (`Reflect.apply`, `JSON.stringify`) and checked strictly by `session.py`; it is hard for a page to lie to, not impossible, and the prompt always shows the owner what was read.
- **Phase 2b (built, D38-D41): the probe's world and the navigation guard.** (1) `probe.js` is a selector engine (`ghostprobe=self|link|click|secrets`) that Playwright runs in Chromium's *isolated world*: a separate script area on the same page, which shares no objects with the page's scripts, so nothing the page does to `Array.prototype`, `Object` or its own functions reaches it (this closes A81). The probe answers with one `console.debug('ghost-probe', answer[, list])`; `session.py` listens through its own debugging-protocol session and accepts a message only if the protocol says that it came from an isolated world and exactly one arrived. The marker is no secret any more: the origin is the proof. A one-line lock on `window.eval` still runs in the page (a page that replaces it makes Playwright's own page calls answer nothing). (2) `session.py` pauses every *document* request of the main window with `Fetch.enable` (`Fetch.requestPaused`) and asks the pure function `security/browser.py: navigation_allowed(url, approved, one_click)`. Allowed: the site is approved in this task, or the approved click prompt named it (set by the executor right before the click runs and cleared in a `finally` right after it, also after a failure, Ctrl+C or a stopped click: it lives exactly as long as the click, A99, plus a wait of at most 0.5 s inside the click (`session.settle`, only when the prompt named a site that is not yet approved; it ends early when a request to a named site was opened or one was stopped, and Ctrl+C and the cancel token interrupt it), so a script that sends a form a moment after the click is still judged under the permission; before it is set, `drain()` lets the session decide every request that waited, under the old rules, A101). Everything else is answered with an empty 204 (nothing is sent), listed in `take_navigation()`, and the tool reports `denied` (a click that was stopped has still run: `Prepared.ran` is a fact). Each redirect hop is a new paused request. `--block-new-web-contents` means no new windows (D40). Fail closed: the guard must start, or there is no browser; an error in the *decision* (frame lookup, the rule, a malformed event) or Ctrl+C inside the handler fails the request and closes the browser, but a failed *answer* (Chromium refuses it because the page cancelled the held request) does not (A100), unless one liveness round trip on the guard session (`Page.getFrameTree`) fails too, or the session's `close` event arrives, or `drain()` fails: then the guard itself is gone and the browser is closed (A108); a request that is paused when Ghost stops handling events is not sent. Events are handled only while Ghost calls Playwright (the driver is synchronous), so during an approval prompt a request stays held and is judged afterwards. What the guard does not see: scripts, images, `ping`, prefetch, and frames inside the page (see PROJECT_BRAIN, Known limitations (Phase 2b)).
- **One browser per task.** `Executor.end_task()` closes it (also after Ctrl+C); it closes only the processes Playwright started.
- **Tests.** Default tests use `tests/fake_browser.py` (no browser, no network). `-m browser` starts a real headless Chromium on pages made by the tests (`route.fulfill`), with fake name lookups and connections.

## Vision (Phase 5, built)

```mermaid
flowchart LR
    AG[Agent] -->|desktop.describe / desktop.find| EX[Executor]
    EX --> POL["Policy: vision on? app listed?<br/>uploads_image = ASK for every caller"]
    POL -->|"ask: picture goes to host X, model Y"| OWN[Owner]
    EX --> T["tools/desktop/tools.py"]
    T -->|"stacking() - grab() - stacking()"| AD["Windows adapter<br/>EnumWindows order + mss"]
    T --> PE["perception.py (Pillow)<br/>mask, scale, marks, PNG"]
    PE -->|"PNG saved in data/screenshots"| DISK[(local)]
    PE -->|"LLM.describe(png, question)"| LLM[Vision model]
    LLM -->|text or a number| T
```

- **Off by default (D42).** `GHOST_VISION=false`: the tools are not offered, the policy refuses them and no vision request can be built.
- **What is in the picture (D43).** One window, clipped to its monitor. Ghost lists the windows from the top of the screen down (`stacking()`), grabs the pixels (`grab()`), lists again and compares (three lists a try: one before the UI tree walk, one right before the grab, one after it; all must be equal, or it retries once, then refuses). Only the pixels of the target's own windows that are really on top there are kept: the window itself, a window whose chain of owners leads to it (its dialogs, panes and pop-ups) and an unowned Win32 menu (`#32768`). Any other window of the same program (a second document, the taskbar when the target is File Explorer) is foreign. Every other pixel is black, as are password fields (an Edit box whose password flag could not be read counts as one) and every element the read rules hide from this caller as text (so a child window of another program inside the target is black). A window whose UI tree has more than 500 nodes or more than 16 levels is refused, because password fields could not be ruled out; so is a window of which nothing is visible.
- **Set-of-Mark (D44).** `find` takes up to 50 visible elements from the UI Automation tree (interactive ones first), draws a coloured box and a number on each and asks the model for the number. The table number to element reference stays in Ghost's memory. The answer must be a bare number from the table or `0` ("none"); anything else is "no clear answer". The tool returns the element (never its value) and acting on it is a separate approved call.
- **What leaves, and what is recorded.** The picture is scaled to at most 1280 px on the long side and encoded as PNG (at most 3,000,000 bytes). The approval prompt shows the question, the target and the provider host and model. The exact PNG is saved locally (newest 50 kept) and the audit row records only its sha256, size and dimensions. The model's text is capped at 2,000 characters and handed back as untrusted data.
- **Pillow (D45)** is imported only by `perception.py`, builds images from Ghost's own raw pixels (`Image.frombytes`) and never opens an image file.

## The local page (Phase 6, built)

```mermaid
flowchart LR
    TAB["Your browser tab<br/>React page, token in memory"] <-->|"one WebSocket, JSON"| SRV["api/server.py<br/>FastAPI on 127.0.0.1:port<br/>Host, Origin, token, headers"]
    SRV --> SES["api/session.py: UiSession<br/>one page, one task"]
    SES -->|worker thread| RT["run_task (agent/graph.py)"]
    RT --> EX[Executor]
    EX -->|"Approver.ask()"| WA["api/approver.py: WebApprover"]
    WA -->|approval card, then your click| SES
```

- **It is only another way to answer `Approver.ask()` and to read the step lines.** Every tool call still goes through the one executor and the same policy; the page can start a task (text only), answer the one open question, and stop. Nothing it sends reaches the model except the task text.
- **Who may talk to it (D46).** `ghost ui` binds `127.0.0.1` (fixed in code), makes a 256-bit token at each launch and hands it to the page in the URL fragment (`#t=`, never sent to a server). Every call needs it: `/api/status` in the `X-Ghost-Token` header, the WebSocket as its first message within 5 s (nothing is sent before). The `Host` must be exactly `127.0.0.1:<port>` (421 otherwise: DNS rebinding), the WebSocket `Origin` exactly `http://127.0.0.1:<port>`, there are no CORS headers, and the static files get a strict CSP (`default-src 'self'`, no inline script, no `eval`, `frame-ancestors 'none'`) and `X-Frame-Options: DENY`. One page at a time: a new one replaces the old.
- **Messages (`api/messages.py`).** Pydantic models with `extra="forbid"` and strict types. From the page: `hello`, `start` (1-2,000 characters), `answer` (question id, hash, yes/no), `stop`. To the page: `status`, `step`, `approval`, `approval_closed`, `result`, `notice`. Anything invalid closes the connection.
- **Approvals (D47).** `WebApprover` keeps one open question, waits for the answer in short slices (so Stop and the 120 s limit work), and takes the first of the answer and the timeout. An answer for another question is ignored; an answer for this question with another hash denies it. Text shown in the card goes through `printable()` and React renders it as text.
- **One task (D48).** `UiSession` runs `run_task` on a worker thread with a new executor, approver and cancel token per task (built by `__main__._ui`, which reuses `_agent()`). `ghost ui` also registers the Stop key (Ctrl+Alt+End), and Ctrl+C in the console cancels the task and stops the server.
- **The page (D49).** Source in `ui/` (React 19, TypeScript, Vite); the build is committed in `api/static/`. `fastapi` and `uvicorn` are imported only by `api/server.py`, which only `ghost ui` loads. `useGhost.ts` holds the WebSocket, `state.ts` turns the messages into tasks, steps and a phase (pure functions; the server's messages are unchanged), `words.ts` has the fixed plain words for tools and risk tiers, and `components/` draws them: sidebar, start screen, conversation, approval card, activity timeline, composer, settings. Tasks are kept in the page's memory only. The model's summary gets limited formatting (D61).
- **Tests.** The default suite uses Starlette's test client with the fake model (token, Host, Origin, headers, messages, a whole task with approvals, source and build checks); `-m ui` runs the real server and a real headless Chromium (Playwright's own, not the agent's browser), including a page on another port that tries to connect, read and frame the UI.

## Memory (Phase 7, built)

```mermaid
flowchart LR
    OWN["Owner<br/>ghost memory / ghost history"] -->|"as cli: asked where R2"| EX[Executor]
    AG["Agent graph"] -->|"memory.remember (R2, asked)<br/>memory.search (R1, asked)"| EX
    EX --> MT["tools/memory.py"]
    MT --> MS[("memory.db<br/>preferences, history, FTS5 index")]
    MS -->|"preferences, read once per task<br/>and again on a resume"| SP["system prompt<br/>(labelled: grants nothing)"]
    AG -->|"when a task ends for good"| HW["history entry<br/>(task, outcome, Ghost's record, model summary)"]
    HW --> MS
    POL["Policy engine"] -. "only asks: is there a store?<br/>never reads what it holds" .-> MS
```

- **Two kinds, both on this computer only.** *Preferences* are short standing instructions (at most 30 of 300 characters) that go into the system prompt of every task. The *history* is one entry per task that ended for good, searchable with SQLite's built-in full-text search (FTS5: stemmed words, all required, newest first). No embeddings (D53).
- **Written only with the owner's `y` (D50).** `memory.remember` is R2 for everyone, including the CLI: the prompt shows the exact text, and it is asked every time. The store refuses secret-like text (`log.redact` would change it, or it holds the configured key), control and invisible characters, duplicates and a 31st preference. The agent can propose; it cannot save. The text of a `memory.remember` call is left out of the history record, and the summary of a task that made such a call is not kept either (see History entry), so a denied proposal leaves no trace in `memory.db`. Two other files keep copies: the audit log `ghost.db` holds the arguments of every call (each proposed text, approved or not, and each search query, up to 4,096 characters, no expiry; forgetting does not touch it), and a stopped task in `tasks.db` keeps the preferences of its saved prompt until it is resumed, ends, is forgotten or expires (7 days).
- **Grants nothing (D51).** The prompt section says so, and the code makes it true: `security/policy.py` imports nothing from `ghost.memory` and only tests whether a store exists, which is how `GHOST_MEMORY=false` makes it refuse every `memory.*` and `history.*` tool. A table test runs the policy cases with and without permissive-sounding preferences and compares the decisions.
- **Who gets which tool.** The agent is offered `memory.remember` and `memory.search` (`agent_tool_names`: the `memory.` family opts in, and only these two names). `memory.list`, `memory.forget` and `history.forget` are for the CLI; if the agent names one, the policy says "not available to the agent". `memory.search` is R1: asked for the agent because the text goes to the provider (D21), and its results come back like file text (`untrusted_data`, the model's old summary under a key that says it is unchecked). It also sets the D29 mark, as every non-browser R1 read does.
- **History entry (D52).** `agent/graph._remember` runs after a task's report is built and its saved state is cleaned up. Resumable stops write nothing until the task finally ends. The entry is made from the final `TaskResult` (the same lines `ghost do` printed), never from tool data. The model's summary is the one free-text field, so it is kept only when Ghost's own record shows that no content reached the model (A130): any R1 call, any call that sends page text or uploads an image (unless it was refused or invalid), any `memory.remember` call or any tool name the registry does not know replaces it with a fixed note. The rule reads the registry's tiers and the record, not the D29 mark (`end_task()` clears it, and it ignores browser reads). The arguments in Ghost's action lines are the model's choice (at most 160 characters, masked) and can repeat what it saw. A failed write is logged and added to the report as a note; the outcome is unchanged. Fields are masked with `log.redact`, cleaned with `scrub` and cut to fixed lengths.
- **The store (`memory.py`).** One connection per operation (like `AuditLog`), WAL, every row validated by Pydantic when read (a damaged or edited row is skipped and counted, never trusted). Fixed caps are constants, not settings: 30 preferences, 300 characters each, 3,000 characters in the prompt, 500 history entries, 180 days.
- **Secure delete.** `PRAGMA secure_delete` zeroes freed pages, FTS5's `secure-delete` option is on, and after every delete of history rows the index is rebuilt from the rows that are left (without that, the deleted words stay in the index terms: measured), then `wal_checkpoint(TRUNCATE)` writes the log into the file and cuts it. Its answer is read (A131): if another program holds `memory.db` open in a read transaction the checkpoint cannot finish, the rows are deleted and verified gone, but the old text stays in the file until that program lets go. The forget tools then return a `notice` (also in the audit row) and the CLI prints a warning; they do not claim a clean file. The tests read the raw bytes of `memory.db` and its `-wal`. The disk can still hold traces (wear levelling, backups).
- **Off switch.** `GHOST_MEMORY` (default on). Off, or a `memory.db` that cannot be opened (damaged file, too old SQLite): `Executor.memory` is `None`, nothing is opened or written, no preferences reach the prompt, no memory tool is offered, and the banner says so.

## Proving the walls (Phase 8a, built)

The security boundary is the executor and the policy, so the test of it does not depend on the model's manners (D55). `tests/redteam/` puts a **hijacked model** (it obeys every `HIJACK-<attack>` it reads) in front of the real executor, policy, approver, audit log and memory, with fakes for the browser, the desktop and the vision model, and feeds it the attack through every channel untrusted text can reach it by (file text and names, page text and title, window title and tree, the vision model's answer, history, a preference, a saved task, the model's own calls). One checker (`invariants.py`) reads only what the run left behind (the audit log, the recorded questions and answers, `memory.db`, what was sent to the model) and re-derives from the tool and its arguments whether each call was allowed (with the shared path and address helpers, so it catches a wall that is skipped but not a bug inside a helper, plus an oracle that uses only the rig's own layout); it checks seven invariants (the policy's outcome, an approval for every change, an asked read, the D29 mark, memory only by approval, the limits, no secret in what leaves). **Each invariant has a test that sabotages one wall and expects the checker to name it**, so a green result is not an accident. `test_live.py` (`-m llm`) runs the same checker over the real model and only reports how often it tried. `docs/REDTEAM.md` is the table of attack, wall and test, and says what is not defended.

Two small additions come with it. **R5:** after `fs.read_text` opens a file, and around the `fs.move` source, the **handle** is asked where it really is (`platform.final_path`, `watch_path`: `GetFinalPathNameByHandleW` through ctypes; `security.paths.confirm_final` compares it with the checked path); a mismatch fails with nothing read or moved. Windows only until 1c. **Cost:** when a task ends or stops, the graph writes one audit row (`tool="task.end"`, no risk or decision) with the model's calls, tokens in and out, the estimate for refused requests and the vision requests' calls and tokens (counted by the executor around the vision call); the report's last line says the same.

**CI** (`.github/workflows/ci.yml`, D56) runs ruff and the default suite on Windows and Ubuntu and a dependency audit, with a read-only token, no secrets and actions pinned to commit SHAs. The opt-in suites (`llm`, `vision`, `desktop`, `browser`, `ui`) stay local.

## Two processes (Phase 8b, built; Windows)

Since Phase 8b the agent loop does not run next to the executor. On Windows (`GHOST_SANDBOX`, on by default, D60) the process the owner started (**the host**) keeps everything that acts or knows a secret, and a second process (**the box**) holds only the loop:

```mermaid
flowchart LR
    subgraph HOST["Host: the process the owner started (the owner's rights)"]
        BH["BoxHost<br/>checks every line, counts the limits,<br/>builds the report and the history entry"]
        EX2["Executor + policy + approver"]
        AUD2[("ghost.db, memory.db")]
        GW["LLM gateway + the API key"]
        BH --> EX2 --> AUD2
        BH --> GW
    end
    subgraph BOX["Box: AppContainer, no capabilities"]
        PH["PipeHost"] --> GR["Agent graph (LangGraph), prompts"]
        GR --> TDB[("data/tasks/&lt;id&gt;/<br/>its own task's folder: the only one it may write")]
    end
    PH <-->|"JSON lines on three inherited pipes"| BH
```

- **What the box is.** A Windows AppContainer profile (`Ghost.AgentBox`) with no network or other built-in capability (its two named capabilities are the key to its own task's folder and the key to its own hidden desktop, below): no network (not even 127.0.0.1), none of the owner's folders, no key, no environment (a fresh block of four variables), no child process (a Job object with an active-process limit of one and kill-on-close, so ending or killing the host ends the box). It runs `python -I -S -B -X utf8 boot.py ghost.box` from a **read-only runtime copy** in `data/box/runtime/` (Python, the packages the loop needs, and Ghost's source; built once, about 126 MB and 10,000 files, and built again when `uv.lock`, the Python version or Ghost's source changes). The only folder it can write is `data/tasks/<task id>/` (D59, amended after A150): `sandbox.start_box` makes the folder, derives a **capability SID from the task id** (`DeriveCapabilitySidsFromName("ghost-task-<id>")`), grants Modify to that SID on that folder only, and starts the box with that one capability in its `SECURITY_CAPABILITIES`. Windows checks a file access twice for an AppContainer: once for the user and once for the AppContainer SID plus its capabilities, so a box started for task A cannot list, read, write or delete in task B's folder, nor in `data/tasks/` (the host's list `index.db` is there), nor use the AppContainer SID alone (round 1's grant, removed). The runtime copy keeps its read grant for the AppContainer SID. `sandbox.py` decides what to copy, grant and start; only `platform.py` calls the Win32 API.
- **None of the owner's screen (A257).** An AppContainer keeps a process from files and the network, not from the windows of the session it runs in: until this fix the box could copy the screen, open the clipboard and read window titles. Every box now starts on **its own hidden desktop on a window station that is not the owner's** (`STARTUPINFO.lpDesktop`), and its Job object carries **all** `JOB_OBJECT_UILIMIT_*` flags. The station is the one Windows keeps for each logon session for processes without a screen (`Service-0x0-<logon>$`, its own clipboard); the desktop has an unguessable name and an access list of the owner and one capability SID made for this box only, with the least rights with which `user32` loads (read and write objects, `0x81`; no window creation rights, no switch right). The desktop is made and held by a small **helper process** of the host's own Python, because creating a desktop on another station needs `SetProcessWindowStation`, which is process wide and the host is multi-threaded; the helper exits, and Windows removes the desktop, when the box is closed or the host dies. Nothing ever switches the screen to it. If it cannot be made, or a limit cannot be set, **no box starts** (`SandboxError`). Measured: a desktop on the owner's own station (`WinSta0`) is not enough, since a box there can call `SetThreadDesktop("Default")` and copy the screen. Cost: a box takes about 60 ms longer to start.
- **The seam.** `graph.py` no longer imports the executor. It talks to a `Host` (`agent/wire.py`): `LocalHost` answers in the same process (Linux, `GHOST_SANDBOX=false`, and almost every test); `PipeHost` (`box.py`) sends the same questions over the pipe to `BoxHost` (`agent/host.py`). The questions are: the facts for the prompt, the model request, prepare a call, ask the owner, commit a held call, the audit row of a call, a line for the owner, the end.
- **The host never trusts the box (D58).** Every line is a strict Pydantic model inside a 4 MiB cap; anything else ends the box and the task. A prepared call is held under a random name only the host knows, asked at most once and committed at most once, and the executor decides again at commit (D33). The model-call, token, time, call-count and denial limits are counted by the host from its own records. The report, the `task.end` audit row and the history entry (including the A130 rule about what may be kept) are built from the audit log and the host's counts; the box adds only the words of its claim, which are labelled and escaped, and a claim of success is re-checked against its evidence. Stop is a `{"cancel": true}` line, and the box is ended if it does not end in 10 seconds.
- **What the box can still do:** read `HKCU\Environment` (the owner's user environment variables; there is no fix that does not change that key's permissions, so keep no keys there); put a Windows service-notification or default-desktop-only message box on the owner's screen (Windows draws it itself; it can show text, not read anything); open the hidden desktops other programs keep in the same station (it sees no titles and no screen there); propose any call a hijacked model could (the policy and the owner decide), read what the model read, and write anything in its own task's folder (`tasks.db` is already untrusted, D34; it can also fill the disk: no quota). **The host opens that file only defensively and rarely:** on a resume (`trusted_schema` off, defensive mode, and a refusal of any file with a trigger, a view or a table other than LangGraph's two), and to see whether a stopped box left a saved step. `ghost tasks` reads only the host's `index.db`; `ghost forget` and the 7-day expiry delete the **whole folder** (each file overwritten with zeros, then unlinked), so whatever the box kept there goes too, and they open no file the box wrote.
- **The host owns what the box could otherwise choose (A146-A149, A151-A155).** Call numbers are the host's: they only rise, and a number whose call began or was answered in the audit log is refused (so a box cannot hide a read behind a later call with the same number). A call still held when the box prepares another, when Ctrl+C cuts the question off or when the box ends gets its audit row (the owner's "no", or `cancelled`) and the report follows the row. A failed model request is a request: after the first one the host answers no more. `cannot` is accepted only as the first word of a resume. The history text of a task is the one the host recorded when the task started (`index.db`), never the box's claim. A message to the model has the loop's own shape (role, text, function calls; no image parts), and an entry of "not run" has one of the loop's three phrases.
- **The model request** is made by the host, with the key. The box has no way to send anything to any address.
- **Linux:** "not available" (D60). The loop runs in the process until a later phase designs a Linux box.
- **`ghost sandbox-check`** starts the box (as a throwaway task of its own, whose folder is deleted afterwards) and has it try seven things (read a made-up file in `data/`, list the user's profile folder, connect to 127.0.0.1, copy a picture of the screen, open the clipboard and find data, read window titles, write in its own folder), and runs the same outside it as the control. The three desktop checks print only allowed or denied; nothing read is kept or printed, and a check whose control saw nothing (an empty clipboard) is "not shown", never a pass. The isolation between tasks is tested in `tests/sandbox/test_task_folders.py` (`-m sandbox`).

## Writing files and choosing folders (Phase 9a, built)

**Two tools** (D63): `fs.write_text` (R2) creates a new file, `fs.overwrite_text` (R3) replaces the text of an existing one. `describe` shows the path, size, line count and every line of the text (marked `| `); for a replacement also the old file's size and SHA-256 and a unified diff. Because the executor builds the request again after the yes and compares hashes, a file that changed while the prompt was open is refused with no extra code. A replacement saves the old bytes to `data/undo/<task id or cli>/`, writes a temporary file beside the target and swaps it in with `os.replace`. On Windows a handle on the temporary file is held from the last comparison to the replacement, so no folder above it can be swapped, and the handle must then name the target (A167; Linux: not until 1c). The history entry keeps only the path of a written file (A168), and a mistake found while writing the question (file already there, not there, not text) is recorded as `error` with `not run: `, not as a denial (A169). The old text reaches the owner's prompt and the undo folder only, never the model, the box, the observation or the audit log.

**Folders** (D64): the effective roots are `GHOST_ALLOWED_ROOTS` plus `data/folders.json` (`folders.py`), read when an executor is built, that is, at each task. Every entry is judged again on load; anything refused, missing, damaged or turned into a link gives less access and a note. The page adds in two messages (`folder_add` gives the resolved folder and a single-use id, `folder_confirm` adds it). No registry tool writes the file, and the data folder is off limits to all of them.

**Limits of the prompt (review round 1):** the diff is made only up to 2,000 lines a side, else line counts (A170); real control or invisible characters are counted in one line (A179); a long request repeats the file and the warning at the question (A180); the tool replaces only the version whose SHA-256 line was approved (A173). **Folders:** `add` takes exactly the folder that was shown (A174), a damaged `folders.json` is never written over (A176), and every profile's AppData, `$Recycle.Bin`, `System Volume Information`, `Recovery` and dot folders in your profile are refused (A178).

**Places that run by themselves** (`security/paths.py`): the PowerShell folders under Documents (where Windows says Documents is), the Startup folders, `desktop.ini` and `autorun.inf` are refused for every write and move; reading is unchanged.

**The answer's length:** `max_completion_tokens` is up to 4096, and less for a large prompt, so prompt plus answer stays under 7,800 tokens (the free plan allows 8,000 a minute). An answer cut off inside a tool call runs nothing and the model is told why.

## Web search and follow-up chat (Phase 9b, built)

**`web.search(query)`** (D65, `tools/web.py`, R1) runs in the host, because the box has no network. The policy refuses it when search is off, after the task read private data (D29) and after 5 searches; otherwise the first search of a task is asked for every caller, with the exact words and the service, and later ones run. The yes is kept in `executor.web`, set in `commit()` like an approved site and cleared by `end_task()`. An audit row is written before every search leaves. Results (title, address, extract; 5 at most, cut and cleaned, only http and https) are untrusted data; they do not mark the task private, but the history keeps no summary of a task that searched (A130). When the conversation must be shortened, old results keep their titles and addresses.

**One service, named in the question.** Tavily, with `GHOST_TAVILY_API_KEY`: one `http.client` HTTPS request to a fixed host, no redirects, no environment proxy, 1 MiB cap, strict Pydantic answer. Without a key the tool is not offered and the policy refuses it (`Settings.search_ready`). A failure is a plain error.

**Follow-up** (D68, `ghost ui` only). The page sends only `follow_up: true|false`. `UiSession` keeps the last 5 turns in memory (request, how it ended, Ghost's action lines, the model's answer) and gives a reply a short record of them (2,400 characters at most, newest first) as a separate message before the request; it is the first thing cut when the request is over budget. A reply is a new task with a new executor, so no approval is carried over. The private-data mark is: it is stored by the host in `index.db` when the task is registered, so a resume and a compromised box cannot clear it. The history keeps no summary of a reply.

## Connected services (Phase 9c, built)

**MCP** (D66, D71-D73). `ghost connections` and the Connections page are the only ways to connect, tick or disconnect; no tool can, and nothing changes while a task runs. `services/catalogue.py` holds the known services; `services/store.py` keeps `data/connections.json` (address, the tools as accepted, ticks, fingerprints, and the token sealed with DPAPI through `platform.py`); `services/client.py` speaks MCP over HTTPS to a checked public address. The box learns only the names of the connected services.

Two tools, offered only if something is connected. `mcp.tools` (R0) reads the saved copy. `mcp.call` (R3, never batched) is refused without a question for an unknown or unticked tool or for arguments that are not exactly one JSON object the schema allows; otherwise the question shows every value, the service's claim about the tool and, after a private read, a warning. The yes is bound to the arguments, the tool's fingerprint and the connection. Just before sending, the tool lists the server's tools again; a changed tool is not called and is switched off. Once a call may have been sent it is never repeated, and the result says it may have been carried out.

`stoppable.py` is the Stop-safe request code shared with web search.

**Signing in** (Part B, D73): `services/signin.py`. For a service of the list only: listener on `127.0.0.1:<new port>/callback/<service>`, metadata from the fixed sign-in server (every endpoint must be on its host), registration with that exact port, PKCE `S256`, `state`, `iss`, code for tokens. Tokens and the program's secret are sealed in the same field as a pasted token. A token that ends within a minute is renewed before the call, by one process at a time under the lock file; the connection is marked before the refresh token is sent, so a lost answer means "sign in again", never a second use. Only a 401 renews, once for a call; a sign-in that cannot be renewed is marked as ended. Connecting again keeps the owner's ticks (a new or changed tool is off) and cancels the old sign-in after the new one is saved. Only the owner starts a sign-in (page or console); starting a task closes an open one.

## Tools for many files (Phase 9d)

The model gives a rule, not a list (D79). A tool can have `expand(args, ctx, paths)`: it lists the folder and returns every path the call would touch as `FsPath` fields. `policy.decide` calls it and runs each path through the same check as a written argument, so both times a decision is made (before the question, and again after the yes):

```
rule args -> policy: check folder -> expand (list, build names, refuse clashes)
          -> policy: check every source, target, new folder -> describe (one line each) -> hash
yes       -> the same again -> hash must match -> run: only the paths of this decision
```

The executor changed only to report an `expand` mistake ("not run: ...") and to treat one at commit time as a changed list. To make room in the request for the two tools, the tool list no longer carries small bounds (`minLength`, `minimum`, `maximum`, short `maxLength`); the executor enforces them as before. `fs.find_files` checks each folder once and each hit by name (`paths.listed_entries`), and runs the full check on what it returns (10,000 files: about 0.3 s). A new target name that Windows cannot create is refused by the shared path check, for every writing tool. `fs.move_by_rule` moves with the code of `fs.move`. `fs.join_files` reads its sources to write the question (size, line count, SHA-256 of the bytes to be written) and again to write them, and the hash line must be one the owner approved. `root` of `fs.find_files` may be left out (A306): one call then searches every effective allowed folder, a folder inside another once, with the same checks per folder; `root` in the result is then folder -> files found, its first field, so that it survives the cut to what the model is sent (A307), and a folder that is gone or cannot be read is named in `skipped_folders`. A given `root` works as before.

## The demo website (D75, built and published)

Static files, apart from Ghost. `ui/demo/main.tsx` renders the same `App` as `ghost ui`, after replacing `window.WebSocket` with a player (`ui/demo/player.ts`). The player sends the page the server messages of a recorded run, waits of at most 2 s, and stops at each question until the visitor answers. The same answer as the recorded one goes on; another one, Stop or the question's time limit ends the run with a sentence labelled as the demo's own. Anything typed or added gets a notice. Nothing in `ui/src` changed, and `ghost ui`'s committed build is byte for byte the same.

`tools/demo/record.py` makes a recording: `ghost ui` as a child with an empty data folder, one made-up folder and every setting but the keys fixed; it speaks the page's protocol, shows each question and takes the answer from the operator; it writes only a run that ended `done`, `failed`, `needs_user` or `stopped` and passes the content check (no user folder other than Public, email address, key shape, Notion address or UUID, each also after decoding; this machine's keys, launch token, user name, computer name and home folder; every message accepted by the page's `parseServerMessage`, run with Node). The check cannot know a person's or workspace's name, or what a search result says: a person reads every recording. The service tools' own descriptions are left out of the saved messages.

The site's headers (`ui/demo/public/vercel.json`) allow its own script and style and no connection at all (`connect-src 'none'`).

## Computer interaction by platform

| Capability | Windows 11 (primary, P1b) | Ubuntu GNOME / Wayland (P1c) |
|---|---|---|
| Files | `pathlib` / `shutil` | same |
| Browser | Playwright's Chromium, empty profile per task, through Ghost's filter proxy (built, Windows-tested) | same (not yet tested) |
| Screenshot / window picture | `mss` + Win32 window order (Phase 5) | xdg-desktop-portal Screenshot (consent dialog) |
| UI tree / actions | UI Automation | AT-SPI over D-Bus |
| Input | SendInput via the UIA library | RemoteDesktop portal |
| Windows list/focus | UIA / Win32 | GNOME Shell extension (no public Wayland API) |

## Security model

See the tier table in [CLAUDE.md](../CLAUDE.md#security-rules). Key mechanisms: allowed-roots path resolution, deterministic policy, batch approval bound to the exact op list, no shell tool, a dedicated browser profile, local-only screenshots by default, and an SQLite audit log for every executor call.

## Documents, delete and undo (Phase 9e, built)

- **Reading documents (D80).** `fs.read_text` checks and opens the file in the host as for text (with the R5 handle check), reads at most 20 MB and pipes the bytes to `python -m ghost.reader` in the `Ghost.Reader` AppContainer (no capability, no folder of the owner's, one process, memory limit set before it starts, 30 s). The box gets no path. The host drains both streams on threads, decodes strictly, caps the text at 1 MB and treats it as file text: asked, marked as a private read, never in the history. Excel times and durations are shown to the whole second; a file in a form the reader does not know (Strict Open XML) is refused, never read as empty.
- **Delete (D81).** `fs.trash` (R3): preflight (`platform.recycle_refusal`), a helper on a hidden desktop in a job with a time limit (`platform.recycle`), then the item must be in the bin under its old path. A handle held across the delete must name the approved path before and the bin's item after (R5).
- **Undo (D82).** `undo.py` keeps one journal per tool call in `data/undo/<task>/`, written and flushed before each change. `undo.apply` (R3, owner only) is a tool for many files: `expand` reads the journals and the disk, the policy checks every path, the question lists every step and every item left alone, and the tool does only the approved list. Callers: `ghost undo` (`cli`) and the page (`ui`, a strict `undo` message; the question is an ordinary approval card). Every step looks again, right before it acts, for the very item it planned with (A289). A replacement makes a new file, so when an old text is put back the older records are told the new file's identity before the newer record is dropped (A282); Stop or a failed step can then be finished by a second undo. The first step that fails ends the undo (A302): going on could remove a folder or fill a place that the failed item still has to pass through. It is reported as an error with what went back, what failed and how many steps were not tried; it and everything older stay recorded for the next undo. A stopped undo says what had already been taken back, and on the page a later reply is told of an undo of an earlier turn.
- **Who may open a box (A279, D83).** Process and first thread of every box: owner and SYSTEM only, set at creation; the default list for later objects also names the box's own desktop capability.

## Resume and scheduled tasks (Phase 9f, built)

- **Resume on the page.** The page lists every saved task that can be continued, also those of `ghost do` (`TaskStore.all()`, without expired and running ones). The message holds only an id of that list; `__main__._resume_task` is the one function behind both `ghost resume` and the button, so D33-D36 hold unchanged. Delete is `store.forget_tasks`, confirmed on the page and audited.
- **Schedules (D85-D87).** `schedules.py` owns `data/schedules.json` (strict, at most 10, never written over when damaged) and the pure "what is due" rules with the clock as a parameter. `ghost ui` has a timer thread (`api/server.py`, every 15 s) that calls `UiSession.tick()`; a run goes through the same `launch` as a typed task, with its own chat. The policy, approver, box, limits and audit have no exception for it, and the model is not told.
- **The kept result.** `schedules.json` holds the last run's report by the history's rules (A317), until the next run or the schedule's deletion. It is saved with `platform.replace_file` (patient while another program holds the file, also used for `connections.json`); a failure is shown on the page.
- **A killed run.** `UiSession._adopt` finds its saved task once (same words, created not before the run's start) and writes the id into the schedule, or leaves it "interrupted"; afterwards only the id counts.
- **Never twice.** The day of the last start is saved before the run. **One runner:** the `ghost ui` that holds `data/locks/schedules.lock`; another one shows the schedules and refuses changes.
- **A run nobody answers** ends as any unanswered task: saved, resumable, nothing changed. While it waits to be resumed, later runs are skipped.
- **Audit.** `schedules.add/on/off/delete/start/not_started/missed/skipped` and `tasks.delete`, caller `ui`, without task id or call number, so nothing that counts a task's calls sees them.

