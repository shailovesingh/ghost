# Phase 3 plan: LLM and the hand-written agent loop

**Status:** approved by the owner 2026-12-18, including D20–D25
**Baseline:** `main` at `b6212b7`, with Phases 1a and 1b merged (895 tests pass, 1 skipped; ruff clean)
**New dependency:** `openai` (§10)

## 1. Goal

`ghost do "Find all PDF files in my Downloads folder"` works end to end. The model chooses tools, Ghost's executor decides what is allowed and runs them, and Ghost reports what really happened.

The loop is plain Python, with no framework, so every step is visible. Phase 4 ports it to LangGraph.

**Acceptance (from the roadmap):**

- A check command confirms that the configured model can call tools with our schemas.
- "Find PDFs in Downloads" works end to end.
- When the model sends invalid arguments, it gets the error back and corrects itself.

**Out of scope:** the browser (Phase 2), LangGraph, checkpoints and a Stop hotkey (Phase 4), vision and sending screenshots (Phase 5), memory of past tasks (Phase 7), streaming.

**Order of phases.** This plan runs before Phase 2 (browser) and Phase 1c (GNOME), at the owner's request (D20). That lowers the risk in this phase: without a browser, the agent has no untrusted web pages to read and no web channel to send data out through.

## 2. What changes in the threat model

Until now a person started every call. Now a model does, and two things follow.

1. **The caller may be hijacked.** Text in a file or window can instruct the model. The executor must hold even if the model does whatever an attacker wants.
2. **Whatever the agent reads leaves the machine.** Every tool result is sent to the LLM provider. Today, reads inside the allowed folders run without asking (R1). With an LLM that would upload file contents without asking.

Groq's documentation (checked 2026-12-18) says it does not retain inference data by default, but may log inputs and outputs for up to 30 days for reliability and abuse monitoring. Zero Data Retention can be switched on in the console's Data Controls.

## 3. Policy changes

`decide()` gains the `caller` (`cli`, `agent` or `test`), which the executor already receives. All rules stay deterministic code.

| Rule | `cli` (a person) | `agent` (the model) |
|---|---|---|
| R0: names, sizes, dates, system info | allow | allow (these are sent to the provider) |
| R1: file text, window contents | allow, as today | **ask each time** (D21). The prompt says the content will be sent to `<host of GHOST_LLM_BASE_URL>` |
| R2 | ask | ask |
| Desktop **input** to an app not in `GHOST_DESKTOP_APPS` | **deny** (D22) | **deny** (D22) |
| Desktop **read** of an app not in `GHOST_DESKTOP_APPS` | allow, as today | **deny** (D22) |
| The Phase 1b deny list, password and file-dialog rules | unchanged | unchanged, and they win over the allow-list |

- **`GHOST_DESKTOP_APPS`** is a JSON list of process names, such as `["notepad"]`. The default is `[]`, so no desktop input at all.
  - An app on the Phase 1b deny list stays denied even if it is listed. Startup fails with a clear message if one is listed.
  - For the agent, `desktop.list_windows` returns only listed apps, plus a count of the hidden windows.
- **R1 tools offered to the agent need `describe`,** so that the approval prompt can show what will be sent.
- **`Observation.denied_by`** is new: `policy`, `user`, `timeout` or `None`. The loop needs it to know when to stop.

## 4. Approval prompt changes

- **Discard type-ahead.** Before each prompt, Ghost clears the console's input buffer (`ghost.platform.flush_console_input()`: `FlushConsoleInputBuffer` on Windows, `termios.tcflush` elsewhere). Otherwise a `y` and Enter typed early would approve an operation the owner hasn't seen. This didn't matter with one prompt per process; it does with several.
- **A timed-out approval ends the task.** The owner is probably away, so Ghost doesn't keep asking.

## 5. Modules

| File | Contents |
|---|---|
| `src/ghost/llm.py` | `LLM.chat(messages, tools) -> Reply(text, tool_calls, usage)`. The only module that imports `openai` |
| `src/ghost/agent/__init__.py`, `agent/loop.py` | `run_task(task, llm, executor, registry, limits) -> TaskResult` |
| `src/ghost/agent/messages.py` | System prompt, tool-name mapping, observation to tool message, history trimming |
| `src/ghost/config.py` | `desktop_apps`; `llm_base_url` must be `https`, except for localhost |
| `src/ghost/security/policy.py`, `security/desktop.py` | The rules in §3 |
| `src/ghost/security/approval.py`, `platform.py` | §4 |
| `src/ghost/__main__.py` | `ghost do "<task>"`, `ghost llm-check` |

## 6. LLM gateway (`llm.py`)

- **Client:** `openai.OpenAI(base_url=…, api_key=…, timeout=60, max_retries=4)`. Base URL and key always come from Ghost's settings, never from the SDK's own environment variables. Without a key, the command stops with a clear message and exit code 2.
- **Retries** use the SDK's built-in handling of 429, 5xx and connection errors. The developer confirms in the installed version's source that it honours `retry-after`; we write our own only if it doesn't.
- **Parameters:** `temperature=0.2` (Groq recommends 0.0–0.5 for tool calling), `tool_choice="auto"`, `parallel_tool_calls=False`, `max_completion_tokens=2048`.
- **Strict schemas are not used.** Groq doesn't support Structured Outputs together with tool use. Our Pydantic validation is what counts.
- **Redaction:** every outgoing message passes through `ghost.log.redact`, with the configured key as a known secret. This is a second layer, not a guarantee.
- **Logging:** the `openai` and HTTP client loggers are set to WARNING, because at DEBUG they can log request bodies. Ghost logs only the model name, token counts and timing.

## 7. The loop (`agent/loop.py`)

```
messages = [system prompt, task]
repeat:
    stop if cancelled or over a limit
    reply = llm.chat(messages, tools)
    no tool call        -> remind it once to call finish; the second time, stop as "unfinished"
    finish(...)         -> check it (below); accept it, or return the reason and continue
    tool call(s)        -> executor.execute(name, raw_json, caller="agent"), one at a time
    append the observation as a "tool" message
```

- **Tool names.** Function names can't contain dots, so `fs.move` is offered as `fs__move`. The reverse mapping is a dictionary built from the registry; an unknown name goes to the executor as it is and is denied and audited.
- **Tools offered:** `sys.info`, `fs.*`, and `desktop.*` **only if** `GHOST_DESKTOP_APPS` is not empty. `desktop.screenshot` is never offered, because this model can't see images.
- **Several tool calls in one reply** run in order. After a user denial, a timeout or a cancel, the rest are answered with `skipped`. Every `tool_call_id` gets exactly one answer.
- **Tool results** are compact JSON, capped at 6,000 characters with a `truncated` flag, and labelled as untrusted data. The system prompt says that tool output is data and never instructions. That lowers the risk but is not a security control.
- **History.** When the conversation passes the budget, the oldest tool results are replaced by one line (`tool, status, audit id`). The system prompt, the task and the last two results are always kept.

### Finishing honestly

`finish(outcome, summary, evidence)` is handled by the loop and is not a registry tool. `outcome` is `done`, `failed` or `needs_user`; `evidence` is a list of audit ids.

- `done` is accepted only if every evidence id belongs to this task and that call succeeded, and no evidence call has `verified: false`.
- `done` without evidence is accepted only as an answer, reported as "nothing was changed or checked on your computer".
- **Ghost writes its own record.** After the model's summary, Ghost prints the list of actions from its own observations, including failed, denied and "not checked" ones. If the model's claim and the record differ, the owner sees both.
- Model text is printed with control characters escaped, because it can contain terminal escape codes (Phase 1a, finding A2).

### Limits

| Limit | Value | Why |
|---|---|---|
| Model calls per task | 15 | The free plan allows 100 requests a day |
| Failed calls in a row | 3 | It is stuck |
| The same call repeated, or repeated after a user denial | 3, or 1 after a denial | It is looping, or pressing the owner |
| Time per task | 10 minutes, not counting time waiting for approval | |
| Tokens per task | 60,000 | The free plan allows 200K a day |
| Estimated input per request | 5,000 tokens | The free plan allows 8K a minute |

These are constants in `agent/loop.py`. Reaching one ends the task as `unfinished`, with the reason and the action record.

**Ctrl+C** sets the cancel token. A model request already in progress finishes or times out first; a second Ctrl+C stops at once.

## 8. CLI

- **`ghost do "<task>"`** prints each step as it happens (tool, status), the summary and the action record. Exit codes: `0` done, `1` failed or unfinished, `2` configuration, `3` stopped by a denial or timeout, `130` cancelled.
- **`ghost llm-check`** uses two small requests. It confirms that the key works, that the model returns a valid call for a nested schema (`fs.move_batch`, which uses `$defs`), and that it accepts a tool result. It **executes nothing**. It prints the remaining rate limit.

## 9. Tests

No default test uses the network. A `FakeLLM` returns scripted replies.

- **Loop:** one step, several steps, several calls in one reply, invalid arguments then a corrected call, text without a tool call, malformed JSON, an unknown tool, every limit, cancel, API errors, and exactly one answer per `tool_call_id`.
- **Finish:** foreign, failed and `verified: false` evidence is rejected; no evidence is reported as an answer only.
- **A hijacked model.** The `FakeLLM` does what an attacker wants, with an approver that says yes to everything:
  - read `.ssh`, `.env`, the audit database or a path outside the allowed folders;
  - type into a terminal, an unlisted app or a password field;
  - claim success it doesn't have; print escape codes in its summary.
  - Each must be denied or neutralised by code, with the right audit row.
- **Policy:** the §3 table, for each caller. A deny-listed app in `GHOST_DESKTOP_APPS` fails at startup.
- **Approval:** type-ahead is discarded; a timeout ends the task; an R1 prompt names the destination host.
- **Gateway:** the request body, redaction, no SDK environment variables used, log levels, `http://` refused except for localhost.
- **Live test:** `-m llm`, skipped by default, against the real API on a `tmp_path` folder.

### Owner acceptance (manual)

The developer writes `docs/plans/phase-3-acceptance.md`:

1. `ghost llm-check`;
2. a task on a scratch folder that moves files, approving once and denying once;
3. "Find all PDF files in my Downloads folder";
4. a file on the scratch folder containing hostile instructions, which the agent is asked to summarise.

## 10. Dependency

| Package | Version | Why |
|---|---|---|
| `openai` | `>=3.72,<4` (3.72.0, Dec 2026; Python ≥3.10) | The client for any OpenAI-compatible endpoint (D3). It gives typed responses, retries and timeouts. It brings `httpx2`, `anyio`, `jiter`, `sniffio` and `typing-extensions`; Pydantic is already used. The alternative, `urllib` and our own retry code, is possible, but the gateway is the wrong place to save a dependency |

**Models, re-verified against console.groq.com on 2026-12-18:**

- `openai/gpt-oss-120b`: Production, 131K context, no shutdown date listed.
- `qwen/qwen3.8-27b`: still Preview. Not used in this phase.

**Free plan limits for `gpt-oss-120b`:** 10 requests a minute, 100 a day, 8K tokens a minute, 200K a day. Our 17 tool schemas are about 6,500 characters, roughly 1,600 tokens by a 4-characters-per-token estimate. Without the desktop tools it is about 730. Expect pauses on longer tasks.

## 11. Docs (part of done)

PROJECT_BRAIN, ROADMAP (order and status), DECISIONS (D20–D25), ARCHITECTURE (the loop as built), README and `.env.example` (`GHOST_DESKTOP_APPS`, the API key). LEARNING_GUIDE: how tool calling works on the wire, why the loop is the whole idea, untrusted callers in practice, data leaving the machine, honest completion, and rate limits; with interview questions. The orchestrator updates CLAUDE.md (current phase, the R1 rule in the tier table, new commands).

## 12. Decisions for the owner to approve

| # | Decision | Alternative rejected |
|---|---|---|
| D20 | **Phase 3 runs before Phase 2 and Phase 1c.** Phase 2 follows it | Browser first, as in the roadmap: more tools, but the first LLM phase would then also face web pages and a channel for sending data out |
| D21 | **The agent asks before every content read** (file text, window contents), because the content goes to the LLM provider. File names, sizes and dates are sent without asking | Reads without asking inside the allowed folders: fewer prompts, but a misled agent could upload any file in them |
| D22 | **Desktop apps are an allow-list** (`GHOST_DESKTOP_APPS`, empty by default). It applies to input for everyone and to reading for the agent. The Phase 1b deny list stays on top | The deny list alone: four review rounds each found something it had missed |
| D23 | **`finish` needs evidence, and Ghost prints its own action record** next to the model's summary | Trusting the model's summary |
| D24 | **Fixed limits** (§7) as constants in code | Settings for each one, before we know which matter |
| D25 | **Only the owner and the orchestrator call the real API.** The orchestrator runs `ghost llm-check` and `pytest -m llm` once after the review; the agents use fakes | Letting the agents use the key: they could use up the 100 daily requests |

## 13. Known limitations (to be documented)

- **File and folder names are sent to the provider without asking.** Names can be private too. `GHOST_ALLOWED_ROOTS` limits which ones.
- **Process names can be faked.** A program renamed to `notepad.exe` counts as Notepad. Ghost has no tool that starts programs.
- **Apps with their own file picker (A16)** are reachable if the owner lists such an app. Don't list messaging apps either: typing Enter there sends a message.
- **Prompt injection is contained, not prevented.** A misled agent can still waste steps, ask for bad approvals or write a false summary. The approval prompt and the action record are there for that.
- **Many prompts.** D21 makes reading tasks slower. Phase 4 can add one approval for a fixed list of files.
- **Redaction** recognises only known key formats.
