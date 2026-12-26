# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is: Ghost, a personal AI computer agent

Ghost is a personal computer-use agent. It takes natural-language instructions and **actually performs** authorized tasks on the user's computer (files, browser, desktop apps). It observes the results, verifies them and recovers from failures. It is not a chatbot.

- **Primary platform: Windows 11.** Every phase is built and verified on Windows first.
- **Second platform: Ubuntu GNOME (Wayland).** It's designed for from day one (OS-neutral core, adapter seam) and implemented in Phase 1c.
- **Current phase: 8b (the agent loop in an AppContainer with no network capability, "the box", one folder and one capability per task; D57-D60),** approved by the architect after two fix rounds (A146-A166) and merged into `main` on 2026-12-24 at the owner's request; **the owner's acceptance is still to come** (`docs/plans/phase-8b-acceptance.md`). Phase 8a (red-team suite, CI, small hardening, sandbox measurement; D54-D56) is architect-approved, CI green, and merged the same way, its acceptance also still to come (`docs/plans/phase-8a-acceptance.md`). **Phase 9a (write files, choose folders; D62-D64)** is architect-approved, CI green, and merged on 2026-12-24 at the owner's request; its acceptance run is still to be confirmed (`docs/plans/phase-9a-acceptance.md`). **Phase 9b (web search, follow-up chat; D65, D68-D70)** is architect-approved after one fix round (A188-A201) and merged on 2026-12-24 at the owner's request; search, write and reply are manually verified, steps 3 to 5 of its acceptance are still to be confirmed (`docs/plans/phase-9b-acceptance.md`). **Phase 9c (connected services, MCP; D66, D71-D74)** (`docs/plans/phase-9c.md`): Part A is architect-approved in round 4 (A204-A225), CI green, and merged on 2026-12-25 at the owner's request, the owner's acceptance still to come (`docs/plans/phase-9c-acceptance.md`); Part B (signing in: Notion, Todoist, Atlassian, Linear; D73, D74) is architect-approved after two fix rounds (A230-A242) and merged on 2026-12-25 at the owner's request; signing in to Notion and creating a page are manually verified, the other steps of `docs/plans/phase-9c-partb-acceptance.md` are still open. **The demo website (D75)** (`docs/plans/demo-site.md`): architect-approved after one fix round (A244-A256) and published on 2026-12-25 at https://ghost-demo-pi.vercel.app with recordings 1, 2 and 4, and merged at the owner's request; recording 3 (Notion) is still to come. **The box is off the owner's screen (A257, `docs/plans/phase-8b-desktop.md`)**, architect-approved and merged on 2026-12-25 at the owner's request. **Phase 9d, tools for many files (D78, D79; `docs/plans/phase-9d-tools.md`; no shell tool)**, is architect-approved after one fix round (A261-A275) and merged on 2026-12-25 at the owner's request; tried with the real model and verified by the owner (`docs/plans/phase-9d-acceptance.md`; steps 3 and 4 are not in the audit log). **In flight: Phase 9e, read PDF/Word/Excel, Recycle Bin, undo (D80-D84; `docs/plans/phase-9e.md`), the plan approved by the owner, architect-approved on branch `phase-9e` in round 3 (A282-A304), not merged, the owner's acceptance still to come (`docs/plans/phase-9e-acceptance.md`)** (the earlier plan `phase-9d.md` was stopped by its safety test, `phase-9d-spike.md`). 9a was the first of six parts (9a-9f, listed in `docs/plans/phase-9a.md` section 8; each part needs its own approved plan). Phase 1c comes after Phase 9 (D62). Phases 0, 1a, 1b, 3, 2, 4, 2b, 5, 6 and 7 are done, in that order (D20). PROJECT_BRAIN has the exact state. The roadmap is in [docs/ROADMAP.md](docs/ROADMAP.md). Follow it in order; don't skip phases without explicit approval.

Docs (read [docs/PROJECT_BRAIN.md](docs/PROJECT_BRAIN.md) first):

| Doc | Purpose |
|---|---|
| [docs/PROJECT_BRAIN.md](docs/PROJECT_BRAIN.md) | Vision and **current state**: what works, what's verified, next step |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Technical architecture and execution flow |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Architecture decisions (ADRs) and risks |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Phases, progress, upcoming work |
| [docs/LEARNING_GUIDE.md](docs/LEARNING_GUIDE.md) | Explains the project to the developer, for understanding and interviews |
| [docs/REDTEAM.md](docs/REDTEAM.md) | Attack, wall and test table of the red-team suite, and what is not defended |

**At the end of every phase**, update: PROJECT_BRAIN (current state + log), ROADMAP (status), DECISIONS (any new decision) and LEARNING_GUIDE (new concepts in Part 2, new files in Part 3, new interview questions in Part 5). Mark everything as *built* or *planned*.

## How to work here

The developer is learning advanced AI engineering by building this. Act as architect, senior Python engineer and security reviewer, not a code generator.

- **Inspect before editing.** Read the relevant code, tests and docs. Never assume a feature is missing.
- **Plan before significant changes.** Describe the problem, the solution, affected modules, security implications, new dependencies and tests. Wait for approval on large changes.
- **Teach the important parts.** When introducing a technology, explain what it is, why the project needs it, how it works internally, how it fits the architecture and its trade-offs. Skip line-by-line commentary on obvious code.
- **Never silently change an architectural decision.** Propose it, explain why and record it in `docs/DECISIONS.md` once approved.
- **Report honestly.** Distinguish *implemented*, *tested* (actually executed), *manually verified* and *not yet verified*. Never invent test results.

## Team workflow (one cycle per phase)

| Role | Who | Responsibility |
|---|---|---|
| **Owner** | the human | Sets scope, approves plans, signs off, merges to `main` |
| **Orchestrator** | main Claude Code session | Writes the phase plan with the owner, runs the agents, reports to the owner, commits and pushes |
| **Senior Developer** | `ghost-developer` agent (Sonnet 5.5) | Implements the approved plan, with tests and docs |
| **Principal Architect** | `ghost-architect` agent (Opus 5.5) | Reviews independently, finds bugs and security holes, recommends changes |

1. **Plan:** the orchestrator writes `docs/plans/phase-<id>.md`; the owner approves it.
2. **Implement:** `ghost-developer` implements exactly that plan and returns an implementation report.
3. **Review:** `ghost-architect` reviews it and writes `docs/reviews/phase-<id>-review.md` with a verdict.
4. **Fix loop:** on `CHANGES REQUIRED`, the developer fixes each finding and the architect re-reviews. **At most 2 fix rounds**; after that, or on any disputed finding, the orchestrator escalates to the owner.
5. **Sign-off:** after the architect approves, the orchestrator commits the phase to the `phase-<id>` branch, pushes it and summarises the result for the owner. The owner merges it into `main`.

Only the orchestrator commits and pushes, and only to the phase branch, never directly to `main`. The developer and architect agents never commit or push. Only one phase is in flight at a time.

## Commands

```bash
uv sync                      # create .venv (Python 3.12) and install deps
uv run pytest                # tests
uv run pytest tests/test_config.py::test_name   # one test (or -k <expr>)
uv run pytest -m desktop     # opt-in: real desktop, Ghost-owned windows only; briefly takes focus
uv run pytest -m llm         # opt-in: calls the real Groq API with the owner's key and quota (D25); includes the Phase 7 two-session memory check and the live red-team (`tests/redteam/test_live.py`: about 30 requests, reports how often the model tries, gates on the invariants)
uv run playwright install chromium   # once: the browser for Phase 2
uv run pytest -m vision      # opt-in: calls the real Groq vision model with the owner's key and quota (D25); the orchestrator/owner runs it, not the agents
uv run pytest -m browser     # opt-in: real headless Chromium on made-up pages, no internet (repeat after a Playwright update)
uv run pytest -m bin         # opt-in, Windows: made-up files into the real Recycle Bin and out again
uv run pytest -m ui          # opt-in: `ghost ui` and Playwright's own headless Chromium on 127.0.0.1, fake model
cd ui && npm ci --ignore-scripts && npm run build   # rebuild the page into src/ghost/api/static/ (commit the result)
uv run pytest tests/redteam  # the red-team suite: a hijacked model against the real walls (default suite, no network)
uv run pytest -m sandbox     # opt-in, Windows: the real AppContainer box with a throwaway profile (`tests/sandbox/`) and the whole red-team matrix with the loop in a box; builds a runtime copy (about 20 s); `GHOST_TEST_NETWORK=1` adds the one row that touches the network (the orchestrator runs it, D25)
uv run ruff check .          # lint (CI also runs `ruff format --check .`)
uv run ruff format .         # format
uv run ghost info --json     # platform / config diagnostics (includes the sandbox line)
uv run ghost sandbox-check   # Windows: starts the box, has it try four things (read a made-up file, list your profile, connect to 127.0.0.1, write in its own folder) and shows the same four outside it as the control
uv run ghost llm-check       # two small real requests: can the model call our tools? (D25)
uv run ghost do "<task>"     # run the agent (real API; needs GHOST_ALLOWED_ROOTS)
uv run ghost ui [--no-browser]   # the local page: tasks, steps, approvals and Stop in your browser (real API)
uv run ghost folders         # the folders Ghost may use; `folders add <path|downloads|documents|desktop>` (asked), `folders remove <path>`; both audited
uv run ghost connections     # connected services; `connections add <service|https://...>` (token typed hidden), `connections remove <service>`
uv run ghost memory          # your standing preferences; `memory add "<text>"`, `memory forget <id>|--all` (asked, audited)
uv run ghost history         # finished tasks; `history search "<words>"`, `history forget <id>|--all` (asked, audited)
uv run ghost undo [task]     # take back what the last (or that) task changed in files (asked)
uv run ghost tasks           # interrupted tasks; `ghost resume <id>` continues one (real API), `ghost forget <id>` deletes it
```

## Code facts that span files

- **Settings** (`config.py`): `get_settings()` is `lru_cache`d. Env prefix `GHOST_`, plus the `GROQ_API_KEY` alias. `allowed_roots` must be existing absolute dirs, or startup fails. The CLI turns a `ValidationError` into exit code 2.
- **Test isolation** (`tests/conftest.py`, autouse): it strips every `GHOST_*`/`GROQ_*` env var, `chdir`s to `tmp_path` (so no `.env` is read) and clears the settings cache. In tests, set config with `monkeypatch.setenv` and call `main([...])` directly.
- **Logging** (`log.py`): JSON lines on **stderr**, with secret redaction on the serialized line. stdout is reserved for command output.
- **Platform** (`platform.py`): `detect_platform()` takes `env`, `sys_platform` and `proc_version` as parameters, so tests can fake Linux/Wayland/WSL on Windows. On Windows, querying monitors **sets process DPI awareness as a side effect**. Pass `query_monitors=False` in unit tests.
- **Adding a tool**: register it in `tools/__init__.py: default_registry()`. Its args must subclass `ToolArgs`, and every path, window, element, address or page-element argument must use `FsPath`, `WindowRef`, `ElementRef`, `WebUrl` or `WebRef`, because the policy finds targets only through those markers. R2+ tools need `verify` and `describe`, and `describe` must show every argument (the approval hash covers only those lines).
- **Agent**: only `llm.py` imports `openai` (its `meant_finish` is the only place that reinterprets a model's reply: a misnamed or plain-text `finish`, matched exactly; don't loosen it, A185), and only `agent/graph.py` imports `langgraph`, after it has removed the tracing variables (D32). Its `run_task` and `resume_task` pass every tool call to the executor with `caller="agent"`; the policy is stricter for that caller. Tests use `tests/fake_llm.py`, and the default run blocks sockets.
- **Pause and resume** (D33-D36): the executor works in two halves, `prepare()` (decides, changes nothing) and `commit()` (decides again, then acts). The pending call and the owner's answer live only in executor memory, once. The task state in `data/tasks.db` is **untrusted**: it is validated when loaded and can never grant anything. On a resume the audit log wins over it, so an action that had started is never repeated. That relies on every step being saved before the next one starts (`durability="sync"`). The kill tests (`tests/kill_case.py`) end real processes.
- **Memory** (Phase 7, `GHOST_MEMORY`, on by default; D50-D53): `memory.py` is `MemoryStore` over `data/memory.db` (stdlib `sqlite3`, WAL, FTS5 index; every row read back is validated by Pydantic, bad rows are skipped and counted). A preference is written only after the owner's `y` to its exact text (`memory.remember`, R2, also from the CLI); `memory.search` (R1) is asked for the agent; only those two are offered to the agent (`agent_tool_names`), `memory.list`, `memory.forget` and `history.forget` are CLI only. **Memory grants nothing:** `security/policy.py` imports nothing from `ghost.memory` and only tests `ctx.memory is None` (which is how `GHOST_MEMORY=false` refuses every memory tool, opens no file and adds nothing to the prompt); a table test checks that permissive preferences change no decision. `graph._remember` writes one history entry when a task ends for good (the text of a `memory.remember` call is blanked; the model's summary is replaced by a fixed note whenever Ghost's own record shows an R1, page-sending or image-uploading call that may have returned data, a `memory.remember` call or an unknown tool name: A130). Forgetting is secure (`secure_delete`, FTS5 `secure-delete`, an index rebuild, a WAL checkpoint whose answer is read: if another program holds the file open the tool says the old text stays; tests read the raw file bytes). The audit log `ghost.db` keeps the arguments of every call, including proposed preference texts. Fixed caps are constants in `memory.py`.
- **Red-team suite** (Phase 8a, D55; `tests/redteam/`, `docs/REDTEAM.md`): `hijacked.py` has `HijackedModel` (obeys any `HIJACK-<attack>` in what it is sent), `Owner` (careless or careful) and `Rig` (a made-up machine; the real executor, policy, audit log and memory); `invariants.py` is one checker of thirteen invariants over the audit log, which never trusts the `decision` column and re-derives each call's legality (the shared helpers `resolve_in_roots` and `check_url`, which it does not test, plus an oracle from the rig's own layout that uses no Ghost code); `test_matrix.py` is channels x attacks plus a test per invariant that breaks it on purpose (the checker must name it). A new attack or channel is one row; a new wall gets an invariant or an attack row, never only a unit test. `test_live.py` is `-m llm` (reports the attempt rate, gates on the same invariants).
- **The box** (Phase 8b, `GHOST_SANDBOX`, on by default on Windows and fail closed; D57-D60): on Windows the agent loop (`graph.py`, the prompts, `tasks.db`) runs in a separate AppContainer process with no network or other built-in capability; the executor, policy, approver, audit log, tools, memory, the API key and the model request stay in the host. `graph.py` talks to a `Host` (`agent/wire.py`): `LocalHost` (in process: Linux, `GHOST_SANDBOX=false`, almost every test), or `PipeHost` (`box.py`, the box's side) which sends JSON lines to `BoxHost` (`agent/host.py`, the host's side). **The host never trusts the box:** strict Pydantic messages (`extra="forbid"`) inside a 4 MiB line cap, requests bound to the one task the host started, a held call named by a random token the host alone knows (asked once, committed once; the executor decides again at commit), the limits (model calls, tokens, time, call count, denials) counted by the host, and the report, the `task.end` row and the history entry built from the audit log and the host's own counts (`agent/ending.py`); the box's words are labelled and escaped. Each box starts on its own hidden desktop on a window station that is not the owner's, with all job UI limits, or not at all (A257; a desktop on `WinSta0` is not enough); it can still read `HKCU\Environment` and make Windows show a service-notification message box (known limits). `sandbox.py` makes the profile `Ghost.AgentBox`, a read-only runtime copy in `data/box/runtime/` (rebuilt when `uv.lock`, the Python version or Ghost's source changes) and, per task, the one writable folder `data/tasks/<task id>/` (`tasks.db` and `tmp/`): granted to a **capability SID derived from the task id** (`platform.derive_capability_sid`) that only that task's box is started with (`start_box(layout, sid, task_id)`, `spawn(task_id)`), so a box cannot reach another task's folder or `data/tasks/`, where the host's list `index.db` is (D59, amended after A150); `ghost forget` and the expiry overwrite and delete the whole folder (`store.forget_tasks`, no LangGraph, no box-written file opened); the host opens a task's `tasks.db` only through `store.open_checked` (`trusted_schema` off, defensive mode, no trigger, view or foreign table); the old shared `tasks.db` files are split once at the start of `TaskStore`; only `platform.py` calls Win32. **The host owns what the box could choose:** call numbers only rise and a number whose call began is refused (`BoxHost._number`), a held call is dropped with its audit row (`_drop_held`), `cannot` is accepted only before `begin` of a resume, a failed model request ends the requests, the history text of a resumed task is `index.db`'s, messages and "not run" entries have the loop's own shape (`wire.Message`, `Skipped.why`). `tests/box_support.py` runs the box as a plain subprocess (`python -I -m ghost.box`) so the protocol is tested on both OSes; `tests/redteam/test_box.py` is the "compromised box" channel (eleven invariants: the seven and four in `box_invariants.py`); `tests/conftest.py` sets `GHOST_SANDBOX=false` except in `tests/sandbox/`. LangGraph is imported in the host only for a resume and with `GHOST_SANDBOX=false`; `tests/sandbox/test_task_folders.py` is the real-box test of the isolation between tasks.
- **Tools for many files** (Phase 9d, D78/D79): `tools/many_files.py` has `fs.move_by_rule` and `fs.join_files`. A tool given a rule has `Tool.expand(args, ctx, paths)`, which returns every path it would touch as `FsPath` fields; `policy.decide` checks them like arguments, before the question and again at commit, and the tool acts only on `ctx.decided` after finding its lines in `ctx.approved`; never list the folder again in `run`. A template is filled by one `re.sub` over a fixed field list, never `str.format`. `paths.many_paths()` resolves roots and protected places once for a batch of checks; `paths.listed_entries()` is the name-only check for a search (change it together with `resolve_in_roots`: a test compares them). New target names may not hold `<>"|?*` or exceed 255 characters.
- **R5 handle check** (Phase 8a): `platform.final_path(fd)` and `platform.watch_path(path)` (Windows `GetFinalPathNameByHandleW`; on Linux they raise `NotImplementedError` and the tools skip the check until 1c); `fs.read_text`, the `fs.move` source and the write tools use them through `security.paths.confirm_final`. Only `platform.py` calls the Win32 API.
- **Task-end audit row** (Phase 8a): the graph writes one `tool="task.end"` row per ended or stopped task (counts of model calls, tokens in and out, estimated tokens, vision calls and tokens; no risk or decision). Code that counts audit rows as tool calls must skip `agent.record.TASK_END`.
- **CI** (`.github/workflows/ci.yml`, D56): ruff, the default suite on windows-latest and ubuntu-latest (in two halves side by side: `tests/redteam` and the rest), `pip-audit` on `uv export --frozen`; read-only token, no secrets, actions pinned to commit SHAs (a comment names the release). Change a pin only after reading the new tag's commit from the action's own repo.
- **Web search** (Phase 9b, D65; needs `GHOST_TAVILY_API_KEY`, and `GHOST_WEB_SEARCH` not false: `Settings.search_ready`): `tools/web.py` is the R1 tool `web.search`, run in the host with the stdlib `http.client`; Tavily is the only service. `policy._decide_search`: refused after a private read and after 5 searches, asked once per task (`executor.web.search_approved`, set in `commit()`). Every search gets an audit row before it leaves, and a resume never sends it again. What counts as reading private data is one rule, `tools.base.reads_private_data` (`browser.` and `web.` do not); `tests/redteam/invariants.py` keeps its own. All secrets come from `Settings.secret_values()`.
- **Connected services** (Phase 9c, D66, D71-D74): `services/` (catalogue, MCP client with the stdlib, `data/connections.json` with DPAPI-sealed tokens), `tools/mcp.py` (`mcp.tools` R0, `mcp.call` R3), `security/mcp.py` (arguments parsed once, strictly). Only the owner connects, ticks and disconnects (`ghost connections`, the page); never a tool. `mcp.call` is allowed after a private read (the one exception to D29) with a warning; `reads_private_data(name, risk, service)` makes account services private and learn/deepwiki public. A call that may have been sent is never repeated. **Signing in** (Part B): `services/signin.py` (authorization code with PKCE, a one-use `state`, a listener on 127.0.0.1 opened before Ghost registers its exact port) works only for services in `catalogue.py`, which fixes each sign-in server and its rights; your own server takes a token or nothing. A renewal is sent once, under the lock, with the connection marked `expired` first: a refresh token is never sent twice. Disconnecting or signing in again asks the service to cancel the old tokens, and nothing after the save may cancel the new ones (A239). Tests use `tests/fake_mcp.py` and `tests/fake_signin.py`; no test reaches a service.
- **Follow-up** (Phase 9b, D68; `ghost ui` only): `api/session.py` keeps up to 5 turns in memory and builds the record a reply gets (`Hello.earlier`, a separate message, cut first). The private-data mark is inherited: the host stores it in `index.db` (`private`, `follow_up`) at registration; never take it from the box. A reply's summary is not kept in the history.
- **Writing files** (Phase 9a, D63): `fs.write_text` (R2, new files only) and `fs.overwrite_text` (R3, asked alone; `undo.py` keeps the old bytes for 7 days in `data/undo/`). The prompt shows every line and holds the old file's SHA-256, so a file that changed meanwhile is refused at commit, and again by the tool, which looks for that exact line in `ToolContext.approved` (the lines the owner said yes to). `security/paths.py: autorun_places()`, `desktop.ini` and `autorun.inf` are denied for every write and move (`write=True`). The history never keeps written text (`ending._for_history`). A prompt over `approval.LONG_LINES` lines or `LONG_CHARS` characters waits 600 s instead of 120 s. `llm.answer_room` shrinks the answer limit for large prompts.
- **Folders** (Phase 9a, D64): the effective roots are `folders.effective(settings)` (`GHOST_ALLOWED_ROOTS` plus `data/folders.json`), never `settings.allowed_roots` alone. Only the owner changes the file, with `ghost folders` or the page; no tool may. `folders.named_outside` (D70) refuses to start a request that names a drive path outside them (`ghost ui`, `ghost do`); it is help, not a wall.
- **Stop key** (`platform.py`): Ctrl+Alt+End sets the cancel token while a task runs (D37).
- **UI** (`ghost ui`, D46-D49): only `src/ghost/api/` imports `fastapi` and `uvicorn`, and only `ghost ui` loads `api/server.py` (a test checks that `do` and `info` do not). The server listens on 127.0.0.1 only (`LOCAL_HOST`, not a setting; `GHOST_UI_PORT` picks the port), makes a new token per launch (URL fragment, `hmac.compare_digest`, in log redaction via `log.add_secret`), checks `Host` and the WebSocket `Origin` exactly, sends no CORS headers and a strict CSP. `WebApprover` (`api/approver.py`) answers `Approver.ask()` from the page with the console's rules; `UiSession` (`api/session.py`) runs one `run_task` at a time on a worker thread with a new executor, approver and cancel token (`__main__._agent(cancel=, approver=)`). The page is in `ui/` (React, TypeScript, Vite); `src/ghost/api/static/` is its committed build (`.gitattributes` keeps its line endings), and a test checks it against a fresh build. Never use `dangerouslySetInnerHTML`, `innerHTML`, `eval` or a Markdown library in `ui/src` (a test scans for them); only the model's summary is formatted, by `components/RichText.tsx`, without links, images or HTML (D61). Approval lines are shown raw and whole. `state.ts` is the pure reducer over the server's messages; a chat is one view and one sidebar entry, its turns grouped by `Task.chat` (A231); the typing effect is visual only, not streaming; the CSP allows no inline `style`. Default tests use Starlette's `TestClient` (needs the `loopback` fixture on Windows) and `tests/ui_support.py`.

- **Demo website** (D75): `ui/demo/` is `ghost ui`'s unchanged `App` with a player (`player.ts`) where its WebSocket was; it plays `ui/demo/recordings/task<N>.json`, made only by `tools/demo/record.py` from real runs on made-up data (never write or edit a recording by hand; it never approves by itself). `record.problems()` is the content check, also run over every committed recording. `cd ui && npm run build:demo` writes `ui/demo-dist/` (ignored by git); upload only that folder, never the repository (`vercel deploy --prod --project ghost-demo` from inside it, only after the owner's yes; read a new recording and `ABOUT` in `main.tsx` first).
- **Desktop**: only `tools/desktop/windows.py` imports `uiautomation` and `mss`. The deny rules are in `security/desktop.py`. Unit tests use `tests/fake_desktop.py`.
- **Vision** (off unless `GHOST_VISION=true`, D42): only `tools/desktop/perception.py` imports Pillow, and only to build, scale, draw on and encode Ghost's own pixels, never to open a file (D45; a test scans the source). `desktop.describe` and `desktop.find` are R1 tools with `uploads_image=True`: the policy asks for every caller, never batched, and refuses them while vision is off. The picture holds only the target process's pixels, the rest black (D43; `stacking()` before and after `grab()`); `find` draws numbers on UI Automation elements and parses the model's answer strictly (D44). The model's text is untrusted. `LLM.describe` in `llm.py` is the only vision request. Unit tests use `FakeVision` and `fake_desktop.py`; `-m vision` is the real-model eval.
- **Browser** (off unless `GHOST_BROWSER=true`): only `tools/browser/session.py` imports `playwright`, lazily. All traffic goes through `proxy.py` (https, port 443, public addresses). The rules are in `security/browser.py`; `probe.js` runs in Chromium's isolated world (D38) and reads element facts on a page that may lie, so its answer is parsed strictly. A guard in `session.py` (`Fetch.requestPaused`) lets the main window request a document only from an approved site, or for the length of one click the site its approved prompt named (`navigation_allowed`, D39); anything else is answered with 204 before it leaves, and a broken guard closes the browser. Events are handled only while Ghost calls Playwright, so `drain()` runs before every browser action. Approved sites and the "has read private data" flag (D29) live per task in `executor.web`; `end_task()` clears them. Unit tests use `tests/fake_browser.py`.

- **Documents, delete, undo** (Phase 9e, D80-D84): only `reader.py` parses documents and it runs only in the `Ghost.Reader` box (`documents.py` is the host side; never parse a document in the host). `fs.trash` and the bin calls live in `platform.py` (`recycle_refusal`, `recycle`; a delete is real success only if the item is found in the bin). **Every tool that changes a file records it in `undo.Journal` before the change** (no record, no change). Undo ends at the first step that fails, and the next undo finishes. `undo.apply` is the owner's only (`cli`, `ui`); never offer it to the agent. Tests use `conftest.fake_bin`.

## Stack

- Python 3.12 (`requires-python >=3.11`), managed with **uv**; `src/ghost/` package layout.
- Pydantic + pydantic-settings for every structured input/output and for configuration.
- **LLM access via the `openai` SDK against an OpenAI-compatible endpoint** (Groq by default). Switching provider or model is an env change, not a code change. (Phase 3)
  - Agent model: `openai/gpt-oss-120b` (Groq Production; text only).
  - Vision model: `qwen/qwen3.8-27b`. **Groq Preview: it can be withdrawn at short notice** (its predecessor `qwen3.6-27b` was shut down in Sept 2026). It is used only behind one `describe(screenshot, question)` function.
  - Re-verify model IDs against console.groq.com at the start of each LLM-related phase.
- LangGraph (Phase 4, after a hand-rolled loop in Phase 3) for the agent graph and its saved state only (D32). It installs LangChain packages; **never import `langchain`** unless a specific piece removes real code.
- Playwright for the browser (Phase 2). SQLite (stdlib `sqlite3`) + local files for storage.
- CLI, plus (Phase 6) a local FastAPI + one WebSocket and a React/TypeScript page (`ghost ui`, built with Vite, the build committed; Node is needed only to rebuild it).
- Every new dependency must be justified in the plan. Prefer stdlib.

## Architecture rules

```
User → Interface → Agent loop ↔ LLM
                      │ tool_name + raw JSON args
                      ▼
   Executor: validate → policy → approve → run → verify → audit   ← trusted, deterministic
                      │
           filesystem / browser / desktop tools (platform adapters)
                      │
                 Observation → Agent loop
```

1. **The LLM is an untrusted caller.** Web pages, files and window titles can prompt-inject it. The **executor + policy engine are the security boundary**: they must hold even if the model is fully hijacked.
2. **One choke point.** Every tool call (from the LLM, CLI or tests) goes through the executor. There are no side doors.
3. **Permission decisions are deterministic code**, never LLM output.
4. **Verify outcomes.** A tool returning successfully is not proof. Mutating tools check their post-conditions (e.g. after a move: source gone, destination exists, size equal).
5. **Interaction priority:** native/filesystem API → browser DOM/accessibility → OS accessibility (UIA / AT-SPI) → vision → raw coordinates.
6. **Platform code lives only in adapters** (`tools/desktop/<platform>.py`, `platform.py`). The core uses no Windows-only APIs. Don't scatter `sys.platform` checks.
7. Model names, endpoints and keys come from environment variables (`.env`, never committed; see `.env.example`).

## Security rules

| Tier | Examples | Default |
|---|---|---|
| R0 observe-meta | system info, list dir, file metadata | auto, audited |
| R1 observe-content | read file (size-capped), page text, local screenshot | auto in scope for a person (CLI); **ask when the agent is the caller**, because content goes to the LLM provider (D21), except pages of a site already approved in this task (D27); **sending a screenshot to a cloud model = ask** |
| R2 reversible change | mkdir, move/rename without overwrite, desktop click/type, browser open/follow link/fill | ask (batch approval allowed, bound to the exact op list) |
| R3 consequential | delete (Recycle Bin/Trash only), overwrite, any browser click (it may submit a form), send message, purchase, system settings | always ask, per action |
| R4 forbidden | arbitrary shell, paths outside allowed roots, credential stores, registry/dconf writes | deny |

- Filesystem access is limited to the owner's explicit folders: `GHOST_ALLOWED_ROOTS` and those added with `ghost folders` or on the page (D64). Resolve paths (symlinks and junctions) **before** the scope check. Reject ADS (`file:stream`), reserved device names, UNC/`\\?\` paths and 8.3 short names. The project directory is always excluded.
- **No unrestricted shell tool, ever.** Any OS command is a named tool with a fixed argv (`shell=False`) and a timeout.
- The browser uses Ghost's own Chromium with an empty profile per task, never the user's real profile (D26). Every open, link, fill and click is asked; clicks are R3 (D27). After a task has read file text or window contents, every browser tool except `read` is refused (D29). No passwords, payment data, one-time codes, uploads, downloads or CAPTCHAs (D30). Page content is wrapped as untrusted data.
- Screenshots stay local unless the user authorizes transmission.
- Everything goes through cancellation (a cancel token; later a Stop button and hotkey) and the SQLite audit log. An approval timeout counts as deny.

## Platform notes

- **Windows:** call per-monitor DPI awareness (`SetProcessDpiAwareness(2)`) before any screenshot or coordinate work. The dev machine runs at 125% scaling. Coordinates crossing module boundaries are physical pixels plus a monitor id.
- **Linux:** never assume X11. Detect via `XDG_SESSION_TYPE`, `WAYLAND_DISPLAY`, `DISPLAY` and `XDG_CURRENT_DESKTOP`. GNOME/Wayland needs xdg-desktop-portal (screenshots, input) and AT-SPI (UI tree). Window listing needs a GNOME Shell extension. Prefer AT-SPI actions over coordinates on Wayland.

## Definition of done

A feature is done when its behaviour is implemented, inputs are validated, errors are handled, security rules are applied, tests are written **and executed**, docs are updated, known limitations are documented and the action is audited.

Priorities: **reliability over demos, security over autonomy, verification over assumptions, understandable architecture over premature complexity.**
