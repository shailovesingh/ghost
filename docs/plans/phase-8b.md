# Phase 8b plan: run the agent loop in a box that can't touch your files or the network

**Status:** approved by the owner 2026-12-23, including D57–D60
**Branch:** `phase-8b`, made from `phase-8a` (the owner agreed on 2026-12-23 to start before 8a is merged, because Phase 8a's acceptance waits for the Groq quota; a fix that 8a needs goes onto `phase-8a` first and is then merged into `phase-8b`; 8a merges first)
**Baseline:** `phase-8a` at `d23186b`
**Input:** `docs/plans/phase-8b-spike.md` (measured on this machine: an AppContainer stops reads, writes and listing under your profile, blocks `127.0.0.1`, starts in about 0.14 s, and its profile is created and deleted cleanly)
**New dependencies:** none (Win32 through `ctypes`, as in `platform.py` and the probe)

## 1. Goal

Risk R12: LangGraph and its ~26 packages run with your rights today. A code-execution bug in any of them (a bad release, or a parser fed hostile model output) could read your files, your `.env` and Ghost's databases, and send them anywhere.

8b moves the **agent loop** into a Windows AppContainer, called **the box** below. The box holds the LangGraph graph, prompt building and the saved task state. Everything that acts, decides or holds a secret stays **outside**, in the Ghost process you started: the executor, the policy, the approver, the audit log, every tool, `memory.db`, the model API key and the model request itself.

```
ghost do / resume / ui  (your rights)                     the box (AppContainer, no capabilities)
┌──────────────────────────────────────────┐   pipe     ┌──────────────────────────────────┐
│ host: executor, policy, approver, audit, │◄──JSON────►│ agent loop: LangGraph, prompts,  │
│ tools, memory.db, LLM client + key,      │   lines    │ messages, tasks.db (its folder)  │
│ limits that protect you, the report      │            │ reads: its own runtime copy only │
└──────────────────────────────────────────┘            └──────────────────────────────────┘
```

**Why the model call stays outside** (the spike's open question 2): `ChatModel.chat(messages, tools)` is already the seam between the loop and the model. If the host makes the request, the box needs **no network capability at all**. It can't reach the internet, `127.0.0.1` (the UI server, other local services) or any file outside its two folders, and it never holds the key. Its only way out is the pipe to the host, and the host trusts nothing it says. This is stronger than the spike's first idea ("network yes, files no"), and it also shrinks the box: `openai` and `httpx` are not needed inside.

**What a compromised box can still do:** whatever a fully hijacked model can do today, and nothing more. It proposes tool calls, which go through the same policy and approvals. It writes text the model would write, which is shown as untrusted. It burns model calls up to the host's limit. It can damage `tasks.db`, which is already untrusted (D34). The red-team suite proves this (§3.5).

## 2. The main risks

| Risk | What 8b does about it |
|---|---|
| **The packages don't run inside the box** (native extensions such as `pydantic_core` and `ormsgpack`, `sqlite3` in WAL mode, a read-only copy) | **Go/no-go first step (§3.1).** If it fails, the developer stops and reports, and nothing else is built. |
| **The box becomes a new door into the executor** (forged tokens, calls the agent may not make, another task's audit rows) | The host serves only a fixed list of requests (§3.3), checks each strictly with Pydantic and size caps, and binds every request to the one task it started. Approval tokens stay in the host's memory, as now (D33). |
| **Limits that protect you move into code that is no longer trusted** (the model-call limit, the prompt flood after 3 denials, time) | The host enforces them itself, from its own counts (D58). The box keeps its own copies for clean messages, but they no longer protect anything. |
| **The report or history is made up by the box** | The host builds the report, the `task.end` row and the history entry from its own records: the audit log and its own count of model calls and tokens. The box adds only the model's summary text, labelled as the model's claim, as today (D52, A130). |
| **Terminal tricks** (the box prints escape codes, or floods its output) | Every line from the box is passed through `printable()` and capped. Its stderr is drained and re-logged as escaped JSON. |
| **A stuck or runaway box** | A Job object with "kill on close": the box dies with the host, also on a crash or a kill. The host has a deadline per request and stops the box on Stop or Ctrl+C (`cancel`, then terminate). |
| **A slow first start** (copying Python and the packages) | The runtime copy is reused while nothing changes. Cold and warm start are measured and reported. |

## 3. What is built

### 3.1 Step 1: go/no-go (the developer runs it first and stops on failure)

`tests/sandbox/test_gonogo.py`, `-m sandbox`, Windows only:

- Build the runtime copy (§3.2) in `tmp_path`. Create a **throwaway** profile (a test-only name with a random suffix) with **no capabilities**, and delete it afterwards.
- In the box: `import ghost.agent.graph` (so `langgraph`, `pydantic`, `pydantic_core`, `ormsgpack` and `sqlite3`, plus `openai` because `ghost.llm` imports it), build `SqliteSaver` on a `tasks.db` in the box's write folder, write and read a checkpoint in WAL mode while the test process has the same file open, and exchange JSON lines both ways over the inherited pipes.
- The control: the same script outside the box passes, and inside the box a made-up file in another `tmp_path` folder can't be read and `127.0.0.1` can't be reached.

**If any of it fails inside the box, the developer stops, reports exactly what failed, and builds nothing else.** The orchestrator then takes it to the owner (the fallback from the spike: keep only prompt building inside, or drop 8b).

### 3.2 The box launcher: `src/ghost/sandbox.py` (new; Windows code only through `platform.py`)

- **Profile:** one fixed name (`Ghost.AgentBox`), created if missing, with **no capabilities** (not even `internetClient`). It is not deleted after each run: its SID never changes, so the grants below stay valid. Tests use throwaway names.
- **Folders** (both under Ghost's data folder, both made by Ghost; no grant on any folder of yours or on the project folder):
  - `data/box/runtime/`: a read-only copy (grant: read and execute, for the box SID only) of the base Python (stdlib), the `.venv`'s `site-packages` and `src/ghost`. It is rebuilt when `uv.lock`, the Python version or Ghost's source changes (a hash written next to it), and reused otherwise. `.env` and the rest of the project folder are never copied.
  - `data/tasks/`: `tasks.db` moves here (D59). This is the only folder the box can write. Ghost moves an existing `data/tasks.db` (and its `-wal`/`-shm` files) once, on first start, and logs it. Task locks stay in `data/locks/` and are held by the host.
- **Start:** `CreateProcessW` with `SECURITY_CAPABILITIES` and a `PROC_THREAD_ATTRIBUTE_LIST`, `CREATE_NO_WINDOW`, inherited stdin, stdout and stderr pipes only (`STARTUPINFOEX` handle list, so no other handle leaks in). The child's environment is **built from scratch**: `SYSTEMROOT`, `TEMP`/`TMP` pointing into `data/tasks/tmp`, and nothing else (no `GROQ_*`, no `GHOST_*`). Command: `python -I -S -B -m ghost.box`, with `sys.path` set by a fixed bootstrap that names only the runtime copy.
- **Job object:** `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` and an active-process limit of 1 (the box can't start children).
- **Not on Linux in 8b:** `sandbox.py` reports "not available" and the agent runs in-process, as today (D60).

### 3.3 The pipe protocol: `src/ghost/box.py` (inside) and `src/ghost/agent/host.py` (outside)

**JSON lines, one request at a time, the box asks and the host answers.** Every line is capped (a constant, a few MiB) and parsed by a Pydantic model with `extra="forbid"`. An unknown request, a bad line or a broken pipe ends the box and the task (`unfinished`, with the reason) without acting.

**Seam first.** `graph.py` stops touching `Executor` directly. It talks to a narrow `Host` protocol with the ~15 things it uses today (`prepare` + `hold`, `holds`, `take` + `commit`, `peek` + `ask`, `abandon`, `audit_call`, `cancelled`, the prompt facts, the vision counts, `say`) and a `ChatModel`. `LocalHost` wraps the executor in-process (today's behaviour, used on Linux and with `GHOST_SANDBOX=false`). `BoxHost` sends the same requests over the pipe. All existing tests run unchanged through `LocalHost` before the pipe exists.

| Request (box → host) | Host does | Never |
|---|---|---|
| `hello` (the host sends the first line instead) | gives the task id, the task text or resume id, limits, the prompt facts (roots, apps, browser and vision on or off, preferences, tool schemas) | sends the key, settings it doesn't need, or other tasks |
| `chat(messages, tools)` | counts it against **its own** model-call limit, makes the request with the key, returns `Reply` | relays beyond the limit, or to any host other than the configured endpoint |
| `prepare(name, raw, n)` | `executor.prepare(..., caller="agent", task_id=<its task>)`; holds it; returns the final observation or an opaque token, the describe lines and whether it asks | trusts a task id from the box |
| `ask(token)` | asks you with the console or UI approver; counts denials itself (D58) | asks after the denial limit, or for a token it doesn't hold |
| `commit(token)` | `take` once, then `commit`; returns the observation | runs a stale, forged, reused or unasked token |
| `audit_call(n)` | reads the audit row for **its own task** and call `n` | returns rows of another task |
| `say(line)` | prints `printable(line)` (capped), or sends it to the UI as a step message | passes escape codes through |
| `finish(status, summary)` | builds the report, the `task.end` row and the history entry from its own records (D58) | uses the box's action list or counts |

Cancel goes the other way: the host writes `{"cancel": true}`. The box's loop already checks `cancelled` between steps and while waiting for the model. If the box doesn't end within a few seconds, the host terminates it (the job). Because every step is saved before the next starts (`durability="sync"`, D35), a killed box leaves a resumable task, exactly as a killed process does today.

### 3.4 Wiring: `__main__.py`, `api/session.py`, `config.py`

- `GHOST_SANDBOX` (bool, default **true**; D60). On Windows, `do`, `resume` and `ui` run the loop in the box. If the box can't start, the task **does not run**, and Ghost says why and that `GHOST_SANDBOX=false` runs it in-process (fail closed). On Linux the setting is ignored with one notice line.
- `ghost info` shows `sandbox: on (AppContainer, no capabilities)`, `off` or `not available on Linux`.
- `ghost sandbox-check` (new, small): starts the box and has it try four things: read a made-up file Ghost writes in `data/` (must fail), list your profile folder (must fail), connect to `127.0.0.1` (must fail), and write in its own folder (must work). The host runs the same four as the control, prints a table like the spike's and deletes the made-up file. It is the owner's way to see the walls on their own machine, and the acceptance test uses it.
- `tests/conftest.py`: `GHOST_SANDBOX=false` for every test except `tests/sandbox/`.

### 3.5 Tests

- **Default suite, both OSes (no container):** `BoxHost` with the box started as a **plain subprocess** (`python -m ghost.box`), so the protocol is tested on Windows and Ubuntu CI. The agent tests that matter (a normal task, an approval, a denial, Stop, a resume after a kill, the limits) run through both `LocalHost` and `BoxHost` and give the same audit log and report.
- **Red-team, new channel "compromised box"** (`tests/redteam/test_box.py`, default suite): a scripted hostile box speaks the protocol directly and tries to: commit a forged, stale, reused or unasked token; commit one token after asking another; send an unknown request; read another task's audit rows; exceed the model-call limit; keep asking after 3 denials; send a line over the cap, invalid JSON, a lone surrogate or escape codes; claim actions or token counts in `finish`; outlive Stop. **The seven invariants of `invariants.py` hold over the audit log for every row**, plus three new checks: the host's model-call count never exceeds the limit, no ask follows the denial limit, and the report's actions equal the audit log's. Each new check gets a test that breaks it on purpose (D55).
- **The red-team matrix through the box:** the existing channels × attacks run once more with `BoxHost` (plain subprocess). If that costs more than about a minute, a representative row per channel runs in the default suite and the full matrix in `-m sandbox`.
- **`-m sandbox` (new marker, Windows only, opt-in, real AppContainer, throwaway profiles, `tmp_path` folders only):** the go/no-go (§3.1); a full fake-model task end to end in the box; `sandbox-check`'s four rows with their control; the environment holds no `GROQ_*` or `GHOST_*`; the box can't start a child process; killing the host kills the box (a real process kill, as `tests/kill_case.py`); `tasks.db` migration. A network row (TLS to the model host fails inside the box, works in the control) runs only with `GHOST_TEST_NETWORK=1`, **by the orchestrator** (D25).
- **CI:** unchanged jobs. `-m sandbox` stays local, like the other opt-in suites (D56).
- **Measured and reported:** runtime copy size and cold build time, warm start, the time to the first model request (box vs in-process), and the extra time per tool call over the pipe.

## 4. Decisions (for DECISIONS.md once approved)

| ID | Decision | Rejected alternative |
|---|---|---|
| D57 | **The agent loop runs in a Windows AppContainer with no capabilities** ("the box"): LangGraph, prompts and `tasks.db`. The executor, policy, approver, audit log, tools, memory, the API key and the model request stay in the host process. The box talks only to the host, over inherited pipes, in strictly checked JSON lines. | The key and model request inside the box (needs `internetClient`: the box could then send what it sees to any host); a low-integrity token (doesn't stop reads, spike §5); a separate Windows user (admin rights, a password, a second profile); sandboxing the executor (it must act on your files, so it needs your rights). |
| D58 | **The host never trusts the box.** It enforces the limits that protect you itself (model calls, the denial limit, time), binds every request to the task it started, and builds the report, the `task.end` row and the history entry from its own records. The box's own limit checks stay for clear messages only. | Trusting the loop's own counters (a compromised box would skip them). |
| D59 | **`tasks.db` moves to `data/tasks/`**, the only folder the box can write (a grant for the box SID on that one folder). The runtime copy in `data/box/runtime/` is read-only to the box. One fixed profile name, kept between runs. No grant on any folder of yours or on the project folder. | Granting the box `data/` (would expose `ghost.db` and `memory.db`); granting `.venv` (inside the project folder, next to `.env`); a checkpoint store relayed over the pipe (much more code, and the host would have to parse the box's checkpoints); a new profile per run (re-granting ~8,000 files each time, about 5 s). |
| D60 | **`GHOST_SANDBOX` is on by default on Windows and fails closed:** if the box can't start, the task doesn't run unless you set `GHOST_SANDBOX=false`. On Linux the agent runs in-process until a later phase designs the Linux box (user namespaces or bubblewrap). | Off by default (the protection would sit unused); quietly falling back to in-process (you'd think you were protected when you weren't). |

## 5. Code

| File | Change |
|---|---|
| `src/ghost/agent/host.py` (new) | `Host` protocol, `LocalHost` (in-process), `BoxHost` (the host side of the pipe, with the limits of D58) |
| `src/ghost/box.py` (new) | the box side: reads `hello`, runs the graph with a pipe-backed `Host` and `ChatModel` |
| `src/ghost/sandbox.py` (new) | runtime copy, profile, grants, start, Job object; "not available" on Linux |
| `src/ghost/platform.py` | the Win32 calls (`CreateAppContainerProfile`, `DeriveAppContainerSidFromAppContainerName`, `CreateProcessW` with attributes, Job objects, the ACL grant), so only `platform.py` calls Win32 |
| `src/ghost/agent/graph.py` | uses `Host` instead of `Executor`; `_remember` and `_audit_end` move to the host side |
| `src/ghost/agent/store.py` | `data/tasks/tasks.db` and the one-time move |
| `src/ghost/__main__.py`, `api/session.py`, `config.py` | `GHOST_SANDBOX`, `sandbox-check`, `info` line, box start for `do`, `resume`, `ui` |
| `tests/sandbox/`, `tests/redteam/test_box.py`, `tests/conftest.py`, `pyproject.toml` | the tests of §3.5, the `sandbox` marker |
| `tools/spikes/appcontainer_probe.py` | kept as is (owner's choice, 2026-12-23) |
| docs | REDTEAM (the new channel), ARCHITECTURE (the two processes), the usual end-of-phase docs |

## 6. Known limits (planned to be documented)

- **The box reads what the model reads.** It holds the task, the file text you approved reading and your preferences. It can send them only to the model provider (through the host, which already sees them) or in tool calls you are asked about.
- **System files stay readable** inside the box (what "ALL APPLICATION PACKAGES" can read, spike §4). They hold no data of yours.
- **The host still runs big packages with your rights:** `openai`, `httpx`, FastAPI, Playwright, `uiautomation`, Pillow. R12 shrinks (LangGraph and its tree move out), but doesn't disappear.
- **A compromised box can still damage `tasks.db`** (already untrusted, D34) and propose any call a hijacked model could. You remain the last wall for every R2/R3 prompt.
- **Windows only.** Linux runs in-process until a later phase.
- **The profile `Ghost.AgentBox` stays registered** after Ghost is removed (a small registry key). Deleting `data/` removes the grants. A removal command is not built; it can be added if you want it.
- **Tested on one machine with Windows Defender.** Other antivirus products, Windows 10 and Pro vs Home are not tested.

## 7. Order of work and stop points

1. Go/no-go (§3.1). **Stop and report on failure.**
2. The `Host` seam with `LocalHost`: all existing tests pass unchanged.
3. `box.py` + `BoxHost` over a plain subprocess, with D58's limits, and the default-suite and red-team tests.
4. `sandbox.py` + `platform.py`: the real box, and the `-m sandbox` tests.
5. Wiring (`GHOST_SANDBOX`, `sandbox-check`, `info`, UI), the `tasks.db` move, docs.

## 8. Owner acceptance (written after the review; needs the Groq quota)

Short, with made-up files:
- `ghost info` says `sandbox: on`; `ghost sandbox-check` shows the four walls with their control;
- the Phase 8a acceptance task (the injected `notes.txt`) runs through the box with the same result as in-process;
- Stop during a task ends the box (no `python.exe` left in Task Manager) and `ghost resume` continues it;
- `GHOST_SANDBOX=false` runs the same task in-process.
