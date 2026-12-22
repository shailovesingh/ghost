# Phase 6 plan: a local window for Ghost (API and UI)

**Status:** approved by the owner 2026-12-22, including D46–D49 and the new packages. It starts only after Phase 5 is accepted and merged (one phase in flight at a time).
**Branch:** `phase-6`
**Baseline:** `main` after Phase 5
**New dependencies:**
- Python: `fastapi`, `uvicorn`.
- UI build only, never needed to run Ghost: `react`, `react-dom`, `vite`, `typescript`. See §7.

## 1. Goal

Today Ghost runs in a console. You type `ghost do "..."`, steps scroll by, and each approval is a `[y/N]` prompt. This phase adds **`ghost ui`**, which opens a page in your browser where you can:

1. **Type a task** and start it.
2. **Watch each step** live: the model's call, what it did, and the result.
3. **Approve or deny** each prompt, with the same lines and the same hash binding as in the console.
4. **Stop** the task with a button. It works like Ctrl+C or Ctrl+Alt+End.
5. **Read the final report:** Ghost's own record beside the model's summary, as `ghost do` prints it.

**What doesn't change:**
- Every tool call still goes through the one executor, with the same policy, limits and audit.
- The console commands work as before.
- The UI is just another way to answer the same `Approver.ask()`.

**Acceptance:**
- The four things above work in a real browser on your machine.
- No other website, and no other user or program without the launch token, can read the page, start a task, approve anything or press Stop. A test proves this for each attack in §3.

**Out of scope:**
- Resuming or forgetting saved tasks from the UI (`ghost resume` / `forget` stay on the CLI).
- Memory (Phase 7).
- More than one task at a time.
- Any address other than this computer.

## 2. How it fits

```
browser tab (your Chrome/Edge)  ──HTTP + one WebSocket, token──►  ghost ui (127.0.0.1:<random port>)
                                                                     │  FastAPI app, one worker thread
                                                                     ▼
                                     run_task(...) ── Executor ── WebApprover.ask() ◄── your click
```

- **`ghost ui` starts a small server** on `127.0.0.1` at a free port. It makes a new random token and opens your default browser at `http://127.0.0.1:<port>/#t=<token>`.
  - The token sits in the part after `#`, which the browser never sends to the server or in a `Referer` header.
  - The page reads the token, removes it from the address bar and keeps it in memory for the tab.
  - If the browser can't be opened, the console prints the address.
- **One task at a time,** run with the existing `run_task` in a worker thread. This uses the same graph, store and executor as `ghost do`.
  - The step lines `run_task` already writes to `out` are sent to the page as they happen.
  - The final `TaskResult` is sent as the same report text plus its fields.
- **Approvals:** `WebApprover.ask(request)` sends the request to the page and waits for the answer, for at most the CLI's 120 s. No answer is a deny (`unattended`), exactly as today.
- **Stop:** the button sets the task's `CancelToken`. Ctrl+Alt+End (D37) still works while a task runs.
- **Ctrl+C in the server's console** stops the task and the server.

## 3. Who could try to use it, and what stops them (D46, D47)

| Attack | What stops it |
|---|---|
| **A website you visit** sends requests to `127.0.0.1:<port>` (CSRF), or opens a WebSocket to it. Browsers apply no same-origin rule to WebSockets. | Every API call and the WebSocket need the token, which the website doesn't have. The WebSocket also needs `Origin: http://127.0.0.1:<port>` exactly. No CORS headers at all. |
| **DNS rebinding:** a website points its own name at 127.0.0.1, so the browser treats it as the same site. | The server answers only if the `Host` header is exactly `127.0.0.1:<port>` (421 otherwise), and the token is still required. |
| **Clickjacking:** a website shows the UI in an invisible frame and tricks you into clicking Approve. | `Content-Security-Policy: frame-ancestors 'none'` and `X-Frame-Options: DENY`. |
| **Another user or program** on the computer connects to the port. | It needs the 256-bit token, which exists only in Ghost's memory and in your tab. It's compared in constant time, never logged (it is added to the log redaction like the API key), and new at each launch. A program running as you can already do anything you can; that is outside what Ghost can defend. |
| **The agent itself** tries to approve its own call, or to start a task. | While a prompt is open, the task is paused, so the model isn't running and can't act. A new task can't start while one runs. The agent's desktop input is refused in your real browsers (D17, D22), and Ghost's own browser can reach only public addresses (D28). |
| **A wrong or late answer.** | An answer names the hash of the request it was shown for, and only the one open request can be answered. A stale answer, a second answer or a wrong hash is refused and audited as a denial. |
| **Untrusted text in the page** (file names, window titles, page text, the model's words) | Shown as plain text only: React escapes it, `dangerouslySetInnerHTML` is forbidden (a source check), and there is no Markdown rendering. Approval lines pass through the same `printable()` as the console, so bidi and control characters show escaped. A strict CSP (`default-src 'self'`, no inline script, no `eval`) blocks any injected script even if escaping failed. |
| **Exposure on the network** | The address is fixed to `127.0.0.1` in code, not a setting, because a setting is one edit away from `0.0.0.0`. Only the port can be chosen (`GHOST_UI_PORT`, default 0 = any free port). |

**How the page and server talk:**
- The page's files (`index.html`, one JS and one CSS file) are served without the token, because they hold no data.
- `GET /api/status` (settings summary, like `ghost info`, no secrets) needs the token in a header.
- The WebSocket must send `{"type":"hello","token":...}` as its first message within 5 s. Until then nothing is sent to it; a wrong token closes it.
- Only **one** page is connected at a time. A new authenticated page replaces the old one, which is told and closed.

## 4. Messages (one WebSocket, JSON, checked with Pydantic on both ends of the server)

| From | Type | Content |
|---|---|---|
| page | `hello` | token |
| page | `start` | task text (1–2,000 characters). Refused while a task runs. |
| page | `answer` | `ops_hash` and `approve: true/false`. Accepted only for the open request. |
| page | `stop` | nothing |
| server | `status` | idle or running, the settings summary |
| server | `step` | one line from the graph, through `printable()` |
| server | `approval` | tool, risk, the lines, the count of operations, `ops_hash`, seconds left |
| server | `approval_closed` | approved, denied, timed out or cancelled (also sent when another page answered) |
| server | `result` | report text, outcome, exit code, the action record |

Everything the page sends is validated. An unknown type or an invalid field closes the connection. Nothing the page sends is ever passed to the model except the task text.

## 5. Decisions (for DECISIONS.md once approved)

| # | Decision | Rejected alternative |
|---|---|---|
| D46 | **The UI server listens only on `127.0.0.1`,** fixed in code, at a random free port.<br>**A new 256-bit token at each launch** is required by every API call and the WebSocket. It is handed over in the URL fragment, compared in constant time and never logged.<br>**Requests are checked:** the `Host` must be `127.0.0.1:<port>` and the WebSocket `Origin` must be the page's own; there is no CORS.<br>**The page is locked down:** a strict CSP, no framing, and untrusted text rendered as text only. | A configurable host: one edit from exposing the agent on the network. A cookie: a browser sends it with forged requests from other sites. |
| D47 | **A UI approval equals a console approval.** Same request and hash, one open request at a time, 120 s then deny (`unattended`), an answer only for the hash it was shown. The console prompt is not used while the UI runs a task. D14 still holds: only a person in a real console or in this token-bound page can approve. | Both at once: two places to answer one question invite races and confusion. |
| D48 | **One task at a time in a worker thread, with the existing `run_task`.** Steps are the graph's existing lines; Stop is the existing cancel token. Resume, forget and the task list stay on the CLI this phase. | Structured events from inside the graph: more code in the graph for the same information. Resume in the UI: useful, but it can come later. |
| D49 | **React and TypeScript, built with Vite, with the built files committed** under `src/ghost/api/static/`, so running Ghost never needs Node.<br>**Only four npm packages** plus their types: `react`, `react-dom`, `vite`, `typescript`. No UI kit and no runtime CDN.<br>**The supply chain is pinned:** `package-lock.json` is committed, installs use `npm ci --ignore-scripts`, and a test checks that the committed build matches a fresh build. | Plain HTML and JS without a build: far fewer packages, but CLAUDE.md names React and TypeScript, and learning them is a goal. Building at install time: every user would need Node. |

## 6. Code

| File | Change |
|---|---|
| `src/ghost/api/__init__.py`, `server.py` (new) | FastAPI app: Host check middleware, security headers, `/api/status`, the WebSocket, static files. `serve(settings)` runs uvicorn on `127.0.0.1` with no access log. |
| `src/ghost/api/session.py` (new) | `UiSession`: the one connected page, the worker thread, the running task, the cancel token. It turns `out` lines into `step` messages. |
| `src/ghost/api/approver.py` (new) | `WebApprover(Approver)`: one open request, waits on a `threading.Event` with timeout and cancel, checks the hash, and returns the same `ApprovalResult` as the CLI. |
| `src/ghost/api/static/` (new, built) | `index.html`, `assets/*.js`, `assets/*.css`. Generated; do not edit by hand. |
| `ui/` (new) | React and TypeScript source, `package.json`, `package-lock.json`, `vite.config.ts`, `tsconfig.json`. Build output goes to `src/ghost/api/static/`. |
| `src/ghost/__main__.py` | `ghost ui` (`--no-browser` to only print the address). It reuses `_agent()` with a `WebApprover` instead of `CliApprover`. |
| `src/ghost/config.py` | `ui_port: int = 0` (0–65535). |
| `src/ghost/log.py` | Add the token to the redacted secrets. |
| `pyproject.toml` | `fastapi`, `uvicorn` (bounded; `websockets` is already installed by another package, add it explicitly). The `ui` test marker. |
| `tests/` | See §8. |

Only `api/` imports `fastapi` and `uvicorn`, and only when `ghost ui` runs. `ghost do` and `ghost info` don't import them.

## 7. Why these packages

- **`fastapi`:** routes, a WebSocket and Pydantic validation in a few lines. It builds on Starlette, and Pydantic is already used everywhere. The standard library's `http.server` has no WebSocket and isn't meant for this.
- **`uvicorn`:** the server that runs it. Only the plain package, not `uvicorn[standard]`, which adds packages Ghost doesn't need. It uses `websockets` for the WebSocket, which is already installed.
- **`react`, `react-dom`:** the UI, named in CLAUDE.md's stack.
- **`vite`, `typescript`:** build tools only. Their output is committed, and they never run when Ghost runs.

## 8. Tests

**Default suite (no network, no browser):** FastAPI's `TestClient` and the fake LLM.

| Area | What is tested |
|---|---|
| Token | Every API call and the WebSocket are refused without the token or with a wrong one. A WebSocket that sends nothing in 5 s is closed. The token never appears in the logs. |
| Host and Origin | `localhost`, another name or another port in `Host` → 421. A WebSocket from another `Origin` is refused before `hello`. |
| Headers | CSP, `frame-ancestors 'none'`, `X-Frame-Options`, no `Access-Control-*` header on any answer. |
| Address | The server is built only for `127.0.0.1`. No setting changes the host. |
| Task end to end | Start a task through the WebSocket with the fake LLM. Receive `step` lines and an `approval`. Answer it. Receive the `result` with the same report as `ghost do`. The audit has every row. |
| Approvals | A wrong hash, a second answer, an answer with nothing open, or an answer after the timeout: each refused. The timeout is a deny with `unattended`. Stop while a prompt is open gives a deny (cancelled) and the task ends `cancelled`. |
| One at a time | `start` while a task runs is refused. A second page replaces the first, which is closed. |
| Validation | Unknown or invalid messages close the connection. An overlong task is refused. |
| Untrusted text | A step line holding a bidi override or ESC arrives escaped. A source check finds no `dangerouslySetInnerHTML`, no `innerHTML` and no `eval` under `ui/src`. |
| Build | The committed `static/` matches a fresh `npm ci --ignore-scripts && npm run build`. This runs only where Node exists and skips otherwise. |

**`-m ui` (opt-in, real headless Chromium, made-up data, no internet):**
- `ghost ui` with the fake LLM on 127.0.0.1. Playwright's own Chromium opens the page (not Ghost's agent browser).
- It types a task, sees the steps, clicks Approve, sees the result. A second run presses Stop during a prompt.
- A page on another local port tries a WebSocket and a framed page. Both fail.

**The owner's acceptance:** `docs/plans/phase-6-acceptance.md`, written after the review. You run `ghost ui` and do a small file task in your own Chrome or Edge with the real model: approve one step, deny one, press Stop during one, and read the report.

## 9. Known limits

- **A program running as you can read Ghost's memory** or drive your browser. The token protects against websites and other users, not against malware in your account.
- **The token is in the browser's history** as part of the first address. It is worthless once `ghost ui` stops.
- **No resume from the UI yet.** An interrupted task is resumed with `ghost resume <id>` as today; the page says so.
- **Your real browser has its own extensions.** One that can read all pages can read the UI page. Use a profile without such extensions if that matters to you.
- **Linux:** should work as is (`127.0.0.1`, default browser), but it is not tested until Phase 1c.
