# Phase 6 review: a local window for Ghost (`ghost ui`, D46-D49)

## Round 1 (2026-12-22)

**Verdict: CHANGES REQUIRED** (2 MAJOR, 3 MINOR, 1 NIT)

Reviewed: `git diff main` on `phase-6` (working tree, uncommitted), plus every untracked file, read in full: `src/ghost/api/{__init__,approver,messages,session,server}.py`, `ui/src/*`, `ui/{package.json,vite.config.ts,tsconfig.json,index.html}`, `.gitattributes`, `tests/ui_support.py` and `tests/test_ui_{approver,session,server,cli,source,live}.py`. I checked them against `docs/plans/phase-6.md`, CLAUDE.md, D14/D17/D22/D28/D32 and the surrounding code: `__main__._agent/_do/_stop_key/_task_store`, `security/approval.CliApprover/printable`, `agent/graph.run_task`, `agent/record.format_report`, `log.JsonFormatter`, `platform.register_stop_hotkey`, and the installed uvicorn 0.58 (`server.capture_signals`, the websockets protocol), Starlette and FastAPI 0.168 (`applications.py`, `telemetry/`).

### What I ran

| What | Result |
|---|---|
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 127 files already formatted |
| `uv run pytest -q` (one process) | **2116 passed, 1 skipped**, 573 deselected (270 s). Matches the report |
| `uv run pytest -m ui -q` | **7 passed** (12 s). Matches |
| `uv run pytest tests/test_ui_source.py -q -rs` | 9 passed: the build-match test **ran and passed** here (`ui/node_modules` is installed) |
| Lockfile and `node_modules` | 70 lockfile entries, all `https://registry.npmjs.org/` with `sha512-`; 50 of them optional (other platforms' binaries); the only `hasInstallScript` is `fsevents` (macOS, optional, and `--ignore-scripts` skips it anyway) |
| Probe: lone surrogates (`"\ud800"`) in `hello.token`, `answer.id` and `start.task` | All three closed with 1008. pydantic-core rejects them while parsing, so `hmac.compare_digest(...encode())` never sees one |
| Probe: a WebSocket to `/other`, `/` and `/assets/x` from a foreign Origin | Refused (disconnect). No traceback |
| Probe: the real server at `GHOST_LOG_LEVEL=DEBUG`, hello plus start | The server logs no frames. The token appears only redacted (`***`) |
| Probe: FastAPI telemetry with `FASTAPI_OTEL_AUTO_CONFIGURE=true` and an OTLP endpoint set | Request served, tracer provider `ProxyTracerProvider` (no-op). Inert today (A125) |
| Probe: **a real console Ctrl+C and Ctrl+Break** to a real `serve()` in a hidden console (`CREATE_NEW_CONSOLE`; the child turns Ctrl+C back on with `SetConsoleCtrlHandler(NULL, FALSE)`; a helper does `AttachConsole` plus `GenerateConsoleCtrlEvent`). A control child confirmed that the event arrives | A122 (output below) |
| Probe: the build from CRLF copies of `ui/` sources, and a scratch git repo with `core.autocrlf=true` | A123 (output below) |

All probes ran in the session scratchpad and were deleted afterwards. Not run:
- `-m desktop` and `-m browser`. No code they use changed. The orchestrator ran both today: 31 passed and 1 skipped, and 527 passed and 4 skipped.
- `-m llm` and `-m vision` (D25).
- Linux.

### Things that held

- **The executor is still the only boundary.** The UI adds exactly one thing: another `Approver`. `_ui.launch` builds a fresh executor through the same `_agent()` with `approver=WebApprover` and the session's cancel token, and runs the same `run_task`. `CliApprover` is built only when no approver is passed, so the console prompt can't answer a UI task. A test proves this with `stdin="y\n"`.
- **Only the task text reaches the model.** `Start.task` → `run_task(task)` → `scrub` → `History.start(system, task)`. That is the path `ghost do "<task>"` takes. `Answer` reaches only `WebApprover.answer`, and `Stop` only `cancel.cancel()`. Every page message is one strict, `extra="forbid"` discriminated union, parsed with `validate_json(strict=True)`, with a frame cap and binary frames refused.
- **WebApprover (D47).**
  - It allows one open question, with a random id per question.
  - The first resolution wins under one lock. The 30-round edge test checks this, along with the result and the `approval_closed` reason agreeing.
  - The timeout gives `timed out` with `unattended=True`, Stop gives `cancelled`, and a real no gives `not approved`. Those are the same `ApprovalResult`s as `CliApprover`.
  - A wrong id is ignored. The right id with a wrong hash denies the question, and the executor audits it.
- **Server walls.**
  - **Host:** `_Guard` is pure ASGI, so it covers HTTP, the WebSocket handshake and the static files, and it accepts exactly one Host header with exactly our value. h11 lowercases names and refuses duplicate Hosts before the app sees them. uvicorn rebuilds the upgrade request from h11's headers, so the WebSocket scope is lowercased too.
  - **Origin:** it is checked before `accept()`, and a refused handshake gets 403.
  - **Hello:** a 5 s deadline, and nothing is sent before it.
  - **Headers:** no CORS, no docs or OpenAPI, no `Server` header, no access log. uvicorn logs go through the redacting JSON handler.
  - **Address:** `bind()` is fixed to `127.0.0.1`, with `SO_EXCLUSIVEADDRUSE`. `GHOST_UI_PORT` is checked as 0-65535.
- **Imports.** A fresh-interpreter test shows that `info`, `tools` and the `do` imports leave `fastapi`, `uvicorn`, `starlette` and `ghost.api` unloaded.
- **The page.**
  - Text only. No `dangerouslySetInnerHTML` or `innerHTML` (I also read the files, not just the regex).
  - The token is taken from the fragment, removed with `replaceState` and kept only in a closure.
  - `parseServerMessage` rebuilds every message field by field, and anything unexpected closes the socket.
  - The buttons arm after 0.6 s, keyed on the question id.
  - The `-m ui` evil-page test shows a foreign WebSocket, `fetch` and frame all failing in a real Chromium, even when the attacker knows the token.
- **The build is byte-identical in this working copy.** I confirmed it independently (but see A123 for a fresh checkout).
- **Docs** are honest about built, tested and not verified. D46-D49 match the plan and record the deviations (question id, armed buttons, the address always printed, the extra CSP directives and `notice`).

### Answers to the orchestrator's questions

1. **`ghost ui` and `ghost do` at the same time.** They work and nothing breaks. They are separate processes with separate executors, approvers, cancel tokens and browser profiles.
   - **Task store:** a lock file per task, so two task ids never contend.
   - **Audit:** a new sqlite connection per write, with `timeout=5`.
   - **Stop key:** the first process to register Ctrl+Alt+End owns it. The other prints "already used by another program" on its own console. For `ghost ui`, that note goes to the server console, not the page, and the page's Stop button still works.
   - **Desktop:** two agents could drive the desktop at once, but two `ghost do` consoles could already do that before this phase, so this is not new.

   *Later:* a cross-process "one agent task at a time" lock, and showing the Stop-key status in the page.
2. **Can the page influence anything beyond the task text and the answers?** No. See "Things that held". A token holder is, by design, the owner. `start` is the same as typing `ghost do "<that text>"`.
3. **Stale answers and double clicks.** They are safe.
   - Each question has a fresh `token_hex(8)` id. An answer with an old id is ignored: no effect, just a log line. A next question with the same hash still has a new id, so a late or doubled click can't answer it.
   - In the page, the card unmounts on `approval_closed`, which always comes before the next `approval` because the queue keeps order. A new card mounts disarmed for 0.6 s, and one click disables both buttons.
   - A reconnecting tab is a fresh mount and is armed afresh. A replaced page is not heard at all (`page is not self.page`).
   - The only narrow edge is A124, a stale card or status that can't approve anything.

### A122 [MAJOR] A real Ctrl+C ends `ghost ui` with a traceback and the "killed by Ctrl+C" exit code; Ctrl+Break skips the clean-up
- **Where:** `src/ghost/api/server.py` `_Server.handle_exit` and `serve()`, around lines 180-190 and 228-249. The cause is uvicorn 0.58 `Server.capture_signals` (`.venv/.../uvicorn/server.py:353-363`).
- **Problem:** After its graceful shutdown, uvicorn restores the previous signal handlers and **re-raises every captured signal** (`signal.raise_signal`).
  - **SIGINT:** the restored handler is `asyncio.Runner`'s. `server.run()` raises `KeyboardInterrupt` out of `serve()`, then out of `main()`. The owner sees a Python traceback on every normal exit. The process ends with `0xC000013A`, and the `return 0` never happens. The task is cancelled correctly first, and `session.shutdown()` still runs in the `finally`.
  - **Ctrl+Break:** this is SIGBREAK, which uvicorn *does* handle on Windows (`HANDLED_SIGNALS += (signal.SIGBREAK,)`). The re-raise hits `SIG_DFL` and the process ends at once (exit code 3), before the `finally`. So `session.shutdown()`'s wait of up to 20 s for the task's clean-up (`end_task` closing the browser, the store lock) never runs.
  - **Tests:** `test_the_first_ctrl_c_also_stops_...` and `test_ctrl_c_with_a_page_open_...` call `handle_exit` by hand on a server run in a thread. Signals are not captured there, so this path is never exercised.
  - **Docs:** PROJECT_BRAIN's limitation says "a console `CTRL_BREAK` is not handled by uvicorn", which is wrong.
- **Evidence:** a real console event to a real `serve()` with a question open (scratch probe, task line from the fake launch):
  ```
  Ctrl+C:     server exited rc 3221225786 after 0.5 s   ASK False cancelled cancelled=True   (no "EXIT 0")
              stderr: ... File ".../ghost/api/server.py", line 245, in serve ... File ".../asyncio/runners.py", line 123, in run
                      raise KeyboardInterrupt()  KeyboardInterrupt
  Ctrl+Break: server exited rc 3 after 0.2 s           ASK False cancelled cancelled=True   (finally never ran)
  ```
- **Recommendation:**
  - Make `ghost ui` end normally after its own graceful stop. One way is for `_Server` to clear uvicorn's captured signals after handling them. Another is to override `capture_signals` with the same install and restore but no re-raise. Catching `KeyboardInterrupt` around `server.run` alone fixes SIGINT, not SIGBREAK.
  - Return 0, or 130 like a cancelled `ghost do`. Pick one and document it.
  - Add a Windows test that sends a **real** console event. The technique from my probe:
    1. Start a small script that calls `serve()` with a fake launch, using `CREATE_NEW_CONSOLE` and a hidden window. Have the child call `SetConsoleCtrlHandler(None, False)` first, because Ctrl+C handling is inherited disabled.
    2. Have a helper run `FreeConsole()`, then `AttachConsole(pid)`, then `SetConsoleCtrlHandler(None, True)`, then `GenerateConsoleCtrlEvent(0 or 1, 0)`.
    3. Assert, for both events: the process exits on its own within a few seconds with the chosen code, there is no "Traceback" on stderr, the open question ended `cancelled`, and a line written after `serve()` returned is present.
  - Fix the CTRL_BREAK sentence in PROJECT_BRAIN.
- **Why it matters:** the one documented way to stop the server should be tested the way the owner will do it. Here a test of the handler hid what the framework does after the handler.

### A123 [MAJOR] The build-match guarantee breaks on a fresh checkout: `.gitattributes` protects the output but not `ui/index.html`
- **Where:** `.gitattributes` (only `src/ghost/api/static/** -text`), `tests/test_ui_source.py::test_the_committed_page_is_the_build_of_this_source`, and the LEARNING_GUIDE 2.39 and D49 claims.
- **Problem:** This machine has `core.autocrlf=true`, so Git checks out `ui/index.html` (and every `ui/src` file) with CRLF. Vite copies `index.html`'s line endings into the built `index.html`. So on any fresh clone, or any checkout that rewrites the file:
  - after `npm ci`, the build-match test fails;
  - following the documented `npm run build` writes a CRLF `static/index.html`, which `-text` then commits byte for byte as a spurious change.

  The JS and CSS are unaffected (minified). It passes today only because the developer's untracked working copy is LF.
- **Evidence:**
  ```
  # build from CRLF copies of ui/ (same node_modules):
  out/assets/index-DdjWn0pC.js, index-U9nLwvNa.css   identical names and bytes
  diff out/index.html static/index.html               lines 1-7 and 10-14 differ (CRLF vs LF)
  # scratch repo, core.autocrlf=true, this .gitattributes, commit then checkout:
  ui/index.html:                   HTML document, ASCII text, with CRLF line terminators
  src/ghost/api/static/index.html: HTML document, ASCII text
  ```
- **Recommendation:**
  - Pin the build inputs to LF, for example `ui/** text eol=lf` (keep the `-text` line for `static/`). Then re-check that the test passes after `git rm --cached -r ui && git checkout -- ui` or a fresh clone.
  - Extend `test_the_built_files_are_not_changed_by_git` to assert the `ui/` rule as well.
  - Correct LEARNING_GUIDE 2.39 so it explains both halves.
- **Why it matters:** a "byte-identical" guarantee only holds if everything that feeds the build is byte-stable, not just what comes out of it.

### A124 [MINOR] A page that connects just as a task ends or a question closes can be left with a stale "running" status or a dead approval card
- **Where:** `src/ghost/api/session.py` `attach()` (lines 117-127), compared with `_work()`'s `finally` (178-186) and `WebApprover.ask()`'s `finally`.
- **Problem:** `attach()` runs on the loop thread without `self._lock`. It builds `self.status()` (`running=True`) and only then queues it. Meanwhile the worker, already writing to the new page, can set `running=False` and queue its own `status`. The page then receives `False` then `True`, and keeps Start disabled with no task. A reload doesn't help, because the token was taken out of the address bar. In the same way, `approver.current()` can return the question just before it is resolved, and the re-sent `approval` lands after its `approval_closed`. The card then stays up until the next question or the result. No approval can come of it, since the old id is refused.
- **Evidence:** code reading. The window is a few microseconds and was not reproduced.
- **Recommendation:** take `self._lock` in `attach()` around "set the page, send status, send the open question", and emit `_approval_open` and `_approval_closed` under the same lock. All are non-blocking puts, and there is no lock inversion: the approver releases its own lock before calling `on_close`. Optionally, in the page, drop the card when its countdown reaches 0.
- **Why it matters:** messages from two threads to one queue are ordered only if the decision and the enqueue happen together.

### A125 [MINOR] FastAPI 0.168's built-in OpenTelemetry is on by default. Inert today, but it should be switched off the way D32 switched off LangGraph's tracing
- **Where:** `src/ghost/api/server.py` `create_app`: `FastAPI(docs_url=None, redoc_url=None, openapi_url=None)`.
- **Problem:** FastAPI now depends on `opentelemetry-api`. It enables `tracing`, `metrics`, `logs` ("including exception messages and stack traces") and `operation_spans` by default. `auto_configure` follows the environment variable `FASTAPI_OTEL_AUTO_CONFIGURE`. Without an OTel SDK in the venv, everything goes to the no-op `ProxyTracerProvider`. I verified that even with `FASTAPI_OTEL_AUTO_CONFIGURE=true` and an OTLP endpoint set, nothing is exported. But the moment any future dependency brings in `opentelemetry-sdk`, or an environment variable configures one, spans and logs about the owner's requests could leave the machine. The plan didn't list the package. PROJECT_BRAIN's log does mention it.
- **Recommendation:**
  - Pass `telemetry={"tracing": False, "metrics": False, "logs": False, "operation_spans": False, "auto_configure": False}` (or the minimum that disables it) in `create_app`.
  - Add one test that asserts telemetry is disabled.
  - Add one sentence to D49 or D46: "`opentelemetry-api` comes in with FastAPI. Only the API, no SDK or exporter, and FastAPI's telemetry is switched off in code."
  - No extra pin is needed: `uv.lock` already pins it.
- **Why it matters:** "off unless configured" by the environment is not "off". Ghost's rule (D32) is that nothing it sends out depends on an environment variable that happens to be set.

### A126 [MINOR] The known-limitation text says a page that leaves can't be asked again, but a reconnecting page receives the open question
- **Where:** `docs/PROJECT_BRAIN.md`, Known limitations (Phase 6): "A page that leaves while a question is open cannot be asked again …". The LEARNING_GUIDE Part 3 `api/approver.py` *Trade-off* has the same idea.
- **Problem:** `attach()` re-sends a still-open question to a new page, and `test_a_new_page_gets_the_open_question_...` proves it. The owner can reopen the printed address within the 120 s and answer. Only when no page comes back does the question time out.
- **Recommendation:** reword it: "…the question stays open for its 120 s. Open the printed address again to answer it; if no page answers, it is a deny that says nobody answered…".
- **Why it matters:** the owner will repeat these limitations in interviews, so they have to describe what the code does.

### A127 [NIT] Small polish
- `ui/vite.config.ts` comment: it names `tests/test_ui_build.py`, but the test is in `tests/test_ui_source.py`.
- LEARNING_GUIDE exercise 13: it says the token is removed in `ui/src/App.tsx`, but that happens in `main.tsx` (`takeToken`).
- `App.tsx`: render `<ApprovalCard key={approval.id} …>` so a new question always mounts a fresh, disarmed card, instead of relying on the effect plus `sent`. (Safe today; see question 3.)
- `WebApprover.ask()` `finally`: settle with `self._resolve(opened, cancelled)` rather than `opened.result or …`. Then a concurrent `answer()` can never return True after `ask()` has already returned a deny. That can only happen if `on_open` raises, which it can't today.

### Summary for the developer

Fix A122 and A123 (both MAJOR), then A124-A126; A127 is optional. No security wall needs to change: every attack in §3 held, both under test and under my probes.

## Round 2 (2026-12-22)

**Verdict: APPROVED** (0 BLOCKER, 0 MAJOR; 1 new MINOR, 1 new NIT remain open, neither blocking)

Re-reviewed: the working tree after fix round 1, meaning `src/ghost/api/{server,session,approver}.py`, `.gitattributes`, `ui/src/App.tsx`, `ui/vite.config.ts`, the rebuilt `src/ghost/api/static/`, the new `tests/test_ui_console_signals.py` and `tests/ui_ctrl_child.py`, the changed `tests/test_ui_{session,server,source}.py`, and the doc changes.

### What I ran

| What | Result |
|---|---|
| `uv run ruff check .` / `ruff format --check .` | All checks passed / 130 files already formatted |
| `uv run pytest -q` (one process) | **2120 passed, 1 skipped**, 575 deselected (170 s). Matches |
| `uv run pytest -m ui -q` | **9 passed** (15 s), including the two real-console tests. Matches |
| `tests/test_ui_source.py -rs` | 10 passed, **no skip**: the build-match test ran |
| My own fresh-checkout check: a scratch repo with `core.autocrlf=true` and this `.gitattributes`, commit, delete, checkout, then a Vite build from the checkout | `ui/` came back LF. The fresh build is **identical** to the scratch copy and to the committed `static/` (`index-DbBJaZFS.js`, `index-U9nLwvNa.css`) |
| The two A124 tests, 6 runs in a row | 6 × 2 passed (about 2.2 s each) |
| Mutations through a pytest plugin in the scratchpad (no repo edits): `attach` without the lock; `_approval_closed` without the lock; `ask()` with the round-1 `finally` | Lockless `attach` fails **both** A124 tests. Lockless `_approval_closed` fails the dead-card test. The old `finally` **passes all tests** (A129) |
| Simulated uvicorn renames: (a) the override of `capture_signals` never called; (b) `_captured_signals` under another name. Applied in pytest **and** in the child, through a scratch `sitecustomize` | Both fail `test_ui_console_signals.py` (a traceback, then a `KeyboardInterrupt` or an `AttributeError`). The **default suite passes both** (84 passed in the server and CLI files; (b) gives only 2 warnings) (A128) |

Not run:
- `-m desktop` and `-m browser`: nothing they use changed. The orchestrator ran 31/1 and 527/4 today.
- `-m llm` and `-m vision` (D25).

All probes were deleted.

### Previous findings

| ID | Status | Notes |
|---|---|---|
| A122 [MAJOR] | **Fixed** | `_Server.capture_signals` wraps uvicorn's own, and in its `finally` empties `_captured_signals` before uvicorn's `finally` restores the handlers and re-raises. The generator order is right: inner `finally`, then the outer restore loop over an empty list. `serve()` returns 0, and its `finally` (`session.shutdown()`) runs. The new opt-in test sends real `CTRL_C_EVENT` and `CTRL_BREAK_EVENT` to a child with its own hidden console, with an open question. It asserts no traceback and no `KeyboardInterrupt`, an answer of `cancelled`, the `after` file written by code after `serve()` returned, and exit code 0. The child gets a dummy key but never builds a model, so no network. The PROJECT_BRAIN text on Ctrl+Break is corrected. Your point 1 is answered under A128 |
| A123 [MAJOR] | **Fixed** | `ui/** text eol=lf` alongside `static/** -text`. `git check-attr` confirms both. A new default-suite test runs the real `.gitattributes` in a scratch repo with `autocrlf=true`, including a CRLF copy being stored as LF. My own end-to-end fresh-checkout build is byte-identical. LEARNING_GUIDE and D49 explain both halves |
| A124 [MINOR] | **Fixed** | `attach()`, `_approval_open` and `_approval_closed` now run under the session lock, like `_start` and the end of `_work`. See your point 2 below. The two interleaving tests catch the mutations above, and their 0.6 s sleep can't cause a false failure (see below) |
| A125 [MINOR] | **Fixed** | `TELEMETRY_OFF` turns off tracing, metrics, logs, operation spans and auto-configure in `create_app`. A test sets `FASTAPI_OTEL_AUTO_CONFIGURE=true` and asserts the config and that `_native_telemetry.enabled()` is False. D49 has the sentence |
| A126 [MINOR] | **Fixed** | PROJECT_BRAIN and the LEARNING_GUIDE trade-off now say a page that connects meanwhile is sent the open question |
| A127 [NIT] | **Fixed** | `vite.config.ts` comment, exercise 13 (`main.tsx`, `takeToken`), `key={approval.id}` (that is why the JS bundle name changed; the build match covers it), and `ask()` settles through `_resolve` in its `finally` (but see A129) |

### Your points

1. **Emptying the private `_captured_signals` under `uvicorn>=0.58,<1`.**
   - It is deliberate and the docstring says why. It also fails loudly, not silently: a rename of either name makes every exit end in a traceback, and `test_ui_console_signals.py` catches both renames (simulated above).
   - The gap: that test is opt-in (`-m ui`). A routine `uv lock --upgrade` checked only with the default suite would ship it. See A128.
   - A theoretical window remains: a second signal that lands between the `clear()` and uvicorn restoring the handlers is still re-raised. That needs two key presses within microseconds, so it is not worth code.
2. **`old.send` / `old.close` under the session lock.**
   - Confirmed safe. `Page.send` is `model_dump_json()` plus `loop.call_soon_threadsafe(queue.put_nowait, …)`. On Windows the proactor's self-pipe socket is non-blocking and `_write_to_self` swallows `OSError`. A closed loop's `RuntimeError` is suppressed. Nothing waits on the loop, so nothing can block while the lock is held.
   - Lock order is always session lock, then approver lock: `attach` takes the session lock and then calls `current()`.
   - The approver never holds its lock while calling back: `on_open` runs after the `with` block, and `on_close` runs after `_open = None` is released. `_resolve` and `answer` never take the session lock. So there is no inversion.
   - `attach` runs on the loop thread and may wait on the session lock for a moment. Every other holder only builds and queues messages and never waits for the loop, so there is no deadlock.

### Also checked

- **The A124 tests' 0.6 s sleep.** With the fix, the worker blocks on the session lock for the whole sleep, so the order is fixed whatever the timing. A slow machine can only make the test pass without proving anything; it can never fail it falsely. The test that the task end is not stuck at "running" then waits on `session._lock` before asserting, so it is deterministic. Its power to detect a regression depends on the worker reacting within 0.6 s, which it did in every run here.
- **`ask()`'s `finally`.** It is now `self._resolve(opened, cancelled)` (a no-op if already settled), then `_open = None`, then `on_close` with `opened.result`. Correct. No test pins it (A129).
- **The rebuilt `static/`** matches the source: the build-match test, plus my independent fresh-checkout build.

### A128 [MINOR] The default suite doesn't notice if uvicorn renames what the Ctrl+C fix relies on
- **Where:** `src/ghost/api/server.py` `_Server.capture_signals`, and `pyproject.toml` `uvicorn>=0.58,<1`.
- **Problem:** The fix overrides `capture_signals` and empties the private `_captured_signals`. If a future uvicorn renames either, every Ctrl+C or Ctrl+Break ends with a traceback again: the re-raise comes back, or an `AttributeError` is raised in the `finally`. Only the opt-in `-m ui` console test catches that.
- **Evidence:** both renames simulated (pytest plus child). The console tests fail; `tests/test_ui_server.py` and `tests/test_ui_cli.py` pass (84) in both cases.
- **Recommendation:** add one cheap default-suite test on the main thread. Build `_Server(uvicorn.Config(app, …), on_exit)`, patch `signal.raise_signal` to record calls, enter `server.capture_signals()`, call `server.handle_exit(signal.SIGINT, None)` inside it, leave, and assert nothing was re-raised and `server.should_exit`. Also assert `"_captured_signals" in vars(server)`. Then a uvicorn upgrade breaks the default run, not the owner's console. Alternatively, cap `uvicorn<0.59` and re-check on each bump, but the test is cheaper to live with.
- **Why it matters:** when you rely on a framework's private detail, the test that proves the dependency should run every time, not only when someone remembers the opt-in suite.

### A129 [NIT] The `ask()` `finally` change from A127 has no test
- **Where:** `src/ghost/api/approver.py` `ask()`, and `tests/test_ui_approver.py`.
- **Problem:** Restoring the round-1 `finally` (`opened.result or cancelled`) passes all 35 approver and session tests.
- **Recommendation:** add one test. Use an `on_open` that raises, then call `ask()` (expect the exception), then check that `answer(id, hash, True)` afterwards returns False.

### Verdict

**APPROVED.** Every round-1 finding is fixed and verified independently. A128 (MINOR) and A129 (NIT) can be fixed now or carried into the next phase; neither touches a security wall. The orchestrator can write `docs/plans/phase-6-acceptance.md` for the owner's run in a real browser with the real model.

### After round 2 (orchestrator)

- **A128 fixed** by the orchestrator. `tests/test_ui_server.py::test_a_captured_ctrl_c_is_not_raised_again_after_the_server_stopped` runs in the default suite, on the main thread. It patches `signal.raise_signal`, calls `handle_exit(SIGINT)` inside `_Server.capture_signals()`, and asserts that uvicorn captured the signal, that `_captured_signals` exists, and that nothing was raised again. It fails when the `clear()` is removed (checked).
- **A129 fixed** by the orchestrator. `tests/test_ui_approver.py::test_a_question_whose_page_could_not_be_told_is_settled_and_cannot_be_answered_later` uses an `on_open` that raises. `ask()` raises, `current()` is None, a late `answer(id, hash, True)` returns False, and `on_close` was called. It fails when the settling `_resolve` in `ask()`'s `finally` is removed (checked).
