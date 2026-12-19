# Phase 4 plan: LangGraph, pause and resume, Stop hotkey

**Status:** approved by the owner 2026-12-19, including D32–D37 and the new packages. Starts after the Phase 2 follow-up is merged
**Baseline:** `main` after the Phase 2 follow-up (A57, A58, A60) is merged
**New dependencies:** `langgraph`, `langgraph-checkpoint-sqlite` (§9)

## 1. Goal

A task survives an interruption. If Ghost crashes, you press Stop, or nobody answers a prompt, `ghost resume` continues the task where it was instead of starting again. And one key combination stops Ghost from anywhere in Windows.

What the model may do does not change. The same executor, policy, prompts and limits apply.

**Acceptance (from the roadmap, made precise):**

- Approving and denying work through a pause in the graph.
- After Ghost is killed at any step, `ghost resume` continues the task, **never repeats an action, and never runs one that wasn't approved in the running session**.
- Reaching a limit still ends the task honestly, also when the task was resumed.
- The Stop hotkey ends a task within 2 seconds while Ghost is waiting for you or for the model.
- All 70 test functions of today's agent loop pass against the new one. A test changes only where this plan changes the behaviour, and each such change is listed in the developer's report.

**Out of scope:** several tasks at once, undoing actions, resuming a browser page or its logins, streaming, a window or tray icon (Phase 6), memory across tasks (Phase 7), Linux hotkeys (Phase 1c).

## 2. What I measured first

A throwaway experiment outside the repo, with LangGraph 1.3.5 and its SQLite storage 3.2.0 (2026-12-19):

| Question | Result | What follows |
|---|---|---|
| Crash after the approval, before the action | On resume the action **ran without asking again**: LangGraph had saved the "yes" | D33 |
| Code before a pause | Runs a second time on resume, as the documentation says | No side effects before a pause (§4) |
| Can the pause happen inside the executor? | No. The pause is an ordinary exception, and the executor's "never raises" handler would swallow it | Split the executor (§3) |
| File text in the saved state | Readable as plain text in the database file | D35 |
| `LANGSMITH_TRACING=true` on the computer | LangGraph tries to reach `api.smith.langchain.com`, a tracing service. Without the variable it made no connection | D32, §7 |
| Where the steps run | All on the main thread. A Playwright page opened in one step worked in the next, and Ctrl+C arrives normally | The browser can stay as it is |

## 3. The executor in two halves

Today `Executor.execute()` does everything in one call, including the question to you. A pause needs a gap in the middle:

```
prepare(tool, args)      validate -> policy -> a final result (denied, invalid), "ready" or "needs approval"
                         ... the graph pauses here and Ghost asks you ...
commit(prepared, answer) policy again -> compare hash -> audit "started" -> run -> verify -> audit
```

- `execute()` stays, as `prepare` + ask + `commit`. The CLI and the tests keep using it, and there is still **one** way to run a tool.
- **The pending approval lives only in the executor's memory.** It can be used once and is never saved. What the graph stores is only the text to display. A forged or saved "yes" therefore opens nothing.
- Audit rows get two new columns, `task_id` and `call_id`, so that a resumed task can find out what happened to a call. Existing databases are extended, not rebuilt.

## 4. The graph

```
START -> model -> prepare -> approve -> act -> (next call, or model) ... -> END
            \-> finish / limits / text-only reply -> END or model
```

| Step | Does | After a crash here |
|---|---|---|
| `model` | Checks limits, sends one request | The request is sent again; nothing has happened on the computer |
| `prepare` | First half of the executor | Runs again; it changes nothing |
| `approve` | Pauses. Ghost shows the normal prompt | You are asked again |
| `act` | Second half of the executor | See below; **never simply repeated** |

**A crash during `act`** is decided from the audit log, which Ghost writes *before* it acts (D12):

| Audit row of this call | Meaning | On resume |
|---|---|---|
| none | It didn't start | Prepare and ask again |
| `started` | It may have run partly or fully | **Not repeated.** The model is told "unknown, look first", and your report says so (D34) |
| finished | It ran, but the result wasn't saved | Not repeated. The model gets the recorded status |

Reads that never need a prompt (R0) are simply repeated.

The hand-written loop is **removed** once the graph passes its tests: two loops would mean two places for security bugs. Its rules (evidence for `finish`, limits, repeated calls, trimming, Ghost's own record, the A61 messages) move over unchanged.

## 5. Saving and resuming

| Command | Does |
|---|---|
| `ghost do "<task>"` | As today. If it is interrupted, it prints the id to resume |
| `ghost tasks` | Lists tasks that can be resumed: id, time, first words, why they stopped |
| `ghost resume <id>` | Shows the task and Ghost's record so far, then continues |
| `ghost forget <id>` / `--all` | Deletes saved tasks |

- **Saved after every step** to `tasks.db` in Ghost's data folder, separate from the audit log.
- **Can be resumed (D36):** a crash, Stop or Ctrl+C, an unanswered prompt, a provider problem. Nothing ever resumes by itself.
- **Can't be resumed:** finished tasks, a reached limit, 3 denials, a denied action that was repeated. Counters continue after a resume, so resuming isn't a way around the limits.
- **Restored:** the conversation, the record, the counters, your denials, and the mark that private content was read (D29), so the web stays closed.
- **Not restored:** approvals, approved sites and the browser page. The model is told that the browser was closed.
- **Settings are read again.** Folders you removed in the meantime are off limits. If the provider or model has changed, Ghost refuses to resume, because the saved text was approved for the old one.
- **One task, one process.** A second `ghost resume` of a running task is refused.

## 6. Stop hotkey

- **Ctrl+Alt+End**, active only while a task runs. It works like the first Ctrl+C: the running step stops at its next safe point, the record is printed, and the task can be resumed.
- Uses the Windows function `RegisterHotKey` through `ctypes` in `platform.py`, with no new package. Ghost only hears this one combination and doesn't see other keys.
- The combination was free on your computer (Ctrl+Alt+F12 was taken). If it is taken when a task starts, the banner says so and Ctrl+C still works.
- **Waiting for the model becomes interruptible.** Today a stop waits until the request is over, in the worst case about 13 minutes by calculation. Ghost will wait in short slices and drop the late answer. A dropped request still counts in the token estimate.
- A long step inside Windows or the browser still has to end by itself (up to 20 seconds for a page load).

## 7. Security

- **The boundary stays the executor.** The graph, its state and the database are outside it and not trusted: whatever they contain, every action passes policy and approval again.
- **No tracing.** Before LangGraph is imported, Ghost removes all `LANGSMITH_*`, `LANGCHAIN_*` and `LANGGRAPH_*` variables from its own process and switches tracing off. A test sets them and proves that no connection is attempted.
- **No objects from the database.** LangGraph's storage has had serious flaws: an SQL injection (CVE-2025-67644, fixed in 3.0.1) and unsafe loading that could run code (CVE-2025-64439 and CVE-2026-28277). Ghost requires newer versions, stores only plain data (text, numbers, lists), allows no other types when loading, never uses pickle, and never builds a storage filter from model text. Damaged or unexpected state means "can't be resumed", not a crash.
- **The folder is already protected:** `fs.*` tools can't reach Ghost's data folder.
- **Only `agent/graph.py` imports `langgraph`.** Nothing imports `langchain`. A test checks both.

## 8. Tests

- **Today's loop tests** run against the graph, with the fake model.
- **Kill tests:** stop the process after every step, including between approval and action and in the middle of an action, then resume in a new process. Check the files on disk: nothing moved twice, nothing moved without a new `y`.
- **Forged state:** a database with a saved "yes", changed arguments, a removed D29 mark, other types, or cut-off data. Required result: no action without a prompt. Someone who can edit Ghost's own files can remove the D29 mark; this is documented as a limit, not prevented.
- **Hotkey:** register, receive, release, and "already taken"; stop during a prompt and during a model request within 2 seconds.
- **Retention:** the file text is gone from the database file after the task ends.
- As always, each rule is removed once to see its test fail.
- **Real model:** only the orchestrator and the owner (D25). After the review, the orchestrator runs one task, kills it and resumes it.

**Owner's acceptance:** stop a file task with the hotkey and resume it; close the console window during an approval prompt and resume; approve a move, resume a killed task and check that it isn't repeated; delete a saved task.

## 9. Dependencies

| Package | Version | Why |
|---|---|---|
| `langgraph` | `>=1.3.5,<2` (18 Dec 2026, Python ≥3.11) | The graph, pausing and resuming |
| `langgraph-checkpoint-sqlite` | `>=3.2,<4` (10 Dec 2026) | Saves the state in SQLite |

**The price:** together they bring in about 26 more packages that Ghost doesn't have today, including `langchain-core` and `langsmith`. The import took about 1.3 seconds in my test, so it happens only for `do`, `resume`, `tasks` and `forget`.

## 10. Docs (part of done)

PROJECT_BRAIN, ROADMAP, DECISIONS (D32–D37), ARCHITECTURE (the graph and the two halves), README (new commands, the hotkey). LEARNING_GUIDE: graphs and state, checkpoints, why a saved approval is dangerous, "at most once" and "at least once", and what LangGraph replaced in the hand-written loop, with interview questions. The orchestrator updates CLAUDE.md.

## 11. Decisions for the owner to approve

| # | Decision | Alternative rejected |
|---|---|---|
| D32 | **Use LangGraph for the graph and its storage only,** with tracing switched off. `langchain-core` and `langsmith` are installed because LangGraph needs them, but Ghost never uses them (extends D2) | **Saving the state ourselves** in a small SQLite table: far fewer packages and probably enough for Ghost. I recommend LangGraph because learning it is a goal of this project, not because Ghost couldn't do without it |
| D33 | **An approval never survives a restart.** After a resume, Ghost asks again | Trusting the saved "yes": fewer prompts, but an old or forged approval could run an action |
| D34 | **An action that was cut off is never repeated automatically.** It is reported as "unknown" and the model has to look first | Repeating it: convenient, but it could send or move something twice |
| D35 | **Saved tasks contain what the agent read, unencrypted, on your computer only.** Deleted when the task ends; interrupted ones after 7 days or with `ghost forget` | Encrypting them: the key would lie on the same computer. Not saving file text: the task couldn't continue |
| D36 | **Only interrupted tasks can be resumed, and only by you.** Reached limits and repeated denials end a task for good | Resuming everything: that would bypass the limits of D24 |
| D37 | **Ctrl+Alt+End stops a running task** | Ctrl+C only: it works only while the console window has the focus. A hotkey library: one more package that can see every key |

## 12. Known limitations (to be documented)

- A resumed task may ask for something you have already approved, because approvals aren't kept.
- After a resume the browser starts empty. A half-filled form is lost.
- If Ghost is cut off in the middle of an action, only you or a new look at the files can tell how far it got.
- The hotkey hasn't been tried while a program with administrator rights has the focus. The owner's acceptance checks it.
- Deleting a saved task removes it from the database file, but traces can remain on the disk itself.
