# Phase 7 review: memory, only what you approve (D50-D53)

## Round 1 (2026-12-23)

**Verdict: CHANGES REQUIRED** (1 MAJOR, 2 MINOR, 1 NIT)

Reviewed: `git diff HEAD` on `phase-7` (working tree, uncommitted), plus every untracked file, read in full: `src/ghost/memory.py`, `src/ghost/tools/memory.py`, `tests/test_memory.py`, `tests/test_memory_agent.py`, `tests/test_memory_cli.py` and `tests/test_memory_live.py`. I checked them against `docs/plans/phase-7.md`, CLAUDE.md, D21/D29/D35/D50-D53, and the code they depend on:
- `security/policy.decide`;
- `executor._run` (the D29 mark) and `Executor.__init__`/`_context`/`end_task`;
- `agent/graph._Run`, `_go`, `_tidy`, `_result`, `run_task`, `resume_task`;
- `agent/record.ActionRecord`/`shown`/`format_actions`/`format_report`;
- `agent/messages.agent_tool_names`/`system_prompt`;
- `storage.AuditLog` (`ARGS_CAP = 4096`), `log.redact`, `security/paths` (the data folder is a denied location);
- `__main__._do/_resume/_ui`, which all pass a `TaskStore`.

### What I ran

| What | Result |
|---|---|
| `uv run ruff check .` / `ruff format --check .` | All checks passed / 138 files already formatted |
| `uv run pytest -q` (one process) | **2275 passed, 1 skipped**, 576 deselected (264 s). Matches the report |
| `uv run pytest -m ui -q` | **9 passed** (15 s) |
| The owner's real `data/` folder after the runs | No `memory.db` was created there; only the old `ghost.db` (Dec 17) |
| Mutation through a pytest plugin in the scratchpad: `_connect` without `PRAGMA secure_delete` | **7 tests fail** (all the raw-byte tests in `test_memory.py`, and both CLI forget tests) |
| Mutation: `_delete` without the `wal_checkpoint(TRUNCATE)` | **1 test fails** (`test_the_log_is_cut_after_a_delete`). The others pass because closing the last connection checkpoints anyway |
| Probe: forget while another connection holds `BEGIN; SELECT …` open | A131 (output below) |
| Probe: a task reads a file and the model's summary quotes it; a denied `memory.remember` that the summary repeats | A130 (output below) |
| Probe: `MemoryStore()` three times on one file, then FTS5 `integrity-check` | Config table `[('secure-delete', 1), ('version', 4)]` (one row, idempotent); integrity check passes; search still works |
| Probe: `MemoryStore()` while another connection holds `BEGIN IMMEDIATE` / a plain read transaction | Writer: `OperationalError: database is locked` after 5.5 s, so memory is off for that run, with a banner. Reader: opens at once |
| Check: `PRAGMA secure_delete` default in this Python's SQLite 3.50.4 | `0`, and `SQLITE_SECURE_DELETE` is not compiled in. So the pragma really matters, and LEARNING_GUIDE exercise 16 works as written |

All probes ran in the session scratchpad and were deleted afterwards. Not run:
- `-m browser`: the orchestrator is running it.
- `-m desktop`: the executor change is the store's construction only, and no desktop code changed. The developer and the orchestrator report 31 passed, 1 skipped.
- `-m llm` and `-m vision` (D25).
- Linux.

### Things that held

- **Memory grants nothing (D51).**
  - `policy.decide` has one new rule. A `memory.`/`history.` tool with `ctx.memory is None` is denied. It runs after the "not offered to the agent" rule, and nothing else in the policy touches memory.
  - The AST test covers `policy.py`, `approval.py` and `paths.py`. The fresh-interpreter `sys.modules` test covers what they import (`security/browser.py`, `security/desktop.py`, `tools/base.py`, which imports `MemoryStore` only under `TYPE_CHECKING`).
  - The table test compares verdict, reason, paths and egress over 14 cases that cover ALLOW, ASK and DENY. It does this before and after four permissive preferences are stored. The in-task test shows the `fs.move` is still asked.
- **No side doors.**
  - Every memory operation is a registered tool reached only through `Executor.execute`. The CLI's `_call` uses `caller="cli"` with the real `CliApprover`, and the agent's calls go through `run_task`.
  - `agent_tool_names` offers only `memory.remember` and `memory.search`. `history.` is not a family at all.
  - If the agent names `memory.list`, `memory.forget` or `history.forget` (dotted or `__`), the policy refuses it before anyone is asked. A test checks that nothing is deleted.
  - The data folder is a denied location (`Executor._denied`), so no file tool can read, move or replace `memory.db`.
- **Every remember is asked, with the exact text.**
  - R2 for every caller. `describe` shows the JSON-quoted text, and the approval hash covers it.
  - The validator refuses control, bidi, zero-width and line-break characters (`str.isprintable`), so the console prompt, the UI card and the model all see the same characters.
  - Neither approver shortens a line.
  - `verify` reads the row back. Each call is its own question. A denial saves nothing and leaves nothing in `memory.db`'s bytes (but see A130 and A132 for the other places the text ends up).
- **Untrusted rows.**
  - `Preference` re-runs `check_text`, and `source` is a two-value `Literal`.
  - `HistoryEntry` has a six-value `status` and length caps.
  - `_valid` skips and counts bad rows. The CLI prints every field through `printable`, and the prompt line goes through `printable` too (a test uses `model_construct` to get past the model).
  - FTS5 input: `match_query` keeps only `\w+` runs and quotes each one, so no quote, operator, column filter or `NEAR` can reach `MATCH`. The 7-case test and the owner's own cases agree.
- **The history write never duplicates and skips resumable stops.**
  - `_remember` runs after `_tidy`. A kill between the two loses the entry; it never doubles it.
  - A non-resumable task whose clean-up failed is refused by `resume_task` ("has ended and cannot be continued") and deleted, so it can't end a second time.
  - A resumable stop writes nothing. The final resumed run writes one entry with `resumed=True` and the whole record. All three production callers pass a `TaskStore`, so "resumable" always means "can actually be resumed".
- **Secure delete works on the paths Ghost itself uses.** One, all, prune and the CLI all go through `_delete`: `secure_delete` on every connection, an index `rebuild` after any history delete, then a TRUNCATE checkpoint. The raw-byte tests catch the removal of either the pragma or the rebuild (mutations above). The one gap is a foreign open reader (A131).
- **The off switch.** With `GHOST_MEMORY=false`: no store, no file, no tool offered, no prompt section, every tool refused for every caller. The CLI exits 3, and `info` never opens the file. A damaged file turns memory off for the run, is left alone and is named in the banner.
- **Docs** mark Phase 7 as implemented and awaiting review, and the real-model test as written but not run. The PROJECT_BRAIN limitations are unusually candid (the 160-character args, the split secret check, the D29 side effect). The exceptions are A130 and A132.

### Answers to the developer's questions

**(a) The split secret check.** Accepted as built. The argument model refuses every *shape* `log.redact` knows before anyone is asked, which is what matters against a hijacked model. The configured key is checked only in the store, after the question. A model cannot learn that key: it is in the environment or `.env`, the project folder and data folder are denied locations, and no tool reads the environment. So the only way to reach that branch is the owner typing their own key into `ghost memory add`, where their console already shows it. Plumbing the key into Pydantic validation (a validation context, or a global redaction list) would add code for no real attacker. The limitation text already says this. No finding.

**(b) Text a hijacked model plants in other calls' arguments.** Accepted, with honest wording. Each `ActionRecord.args` is `shown(raw)`: `printable`, 160 characters. Errors are 300 characters, and I checked every `ToolError` f-string: they hold paths, coordinates and fixed phrases, never file, page or window text. Two points make this acceptable:
- The audit log already keeps the same arguments up to 4,096 characters, with no expiry.
- The history is reachable by the model only through an asked search, and its results come back as `untrusted_data`.

But D52's "never file, page or window content" must say that the record's arguments are the *model's* choice and can repeat what it saw. That belongs in the D52 text change under A130.

**(c) Rebuild-on-delete, and `secure-delete` in `__init__`.**
- **The rebuild design is sound.** Its cost is O(rows), and rows are at most 500 short ones. It is also correct after a hand edit, where the incremental FTS5 `'delete'` command (which needs the exact old values) would leave stale terms or corrupt the index.
- **The FTS5 `secure-delete` option is effectively redundant.** It only affects incremental deletes, and Ghost never does one. Keeping it as defence in depth is fine. Its only cost is the 3.42 floor (see A133).
- **The `__init__` insert is idempotent.** One config row after three opens, and the integrity check passes. It is a write transaction on every executor construction, so a foreign writer holding the file for more than 5 s turns memory off for that run. That is acceptable and visible in the banner.

**(d) The D51 import guard does not cover the executor.** Correct, and acceptable. The executor must import `MemoryStore` to build the one store. It opens the file and writes the schema and config, then passes the object into `ToolContext`. It never calls `preferences()`, `history()` or `search()`, and no decision depends on it. The words "the executor never reads `memory.db`" are slightly off (A133). A source-scan test that `executor.py` touches `self.memory` only in `__init__` and `_context` would be cheap, but it is optional.

### Answers to the orchestrator's findings

1. **Forget can report success while the text is still on disk.** **Confirmed** and filed as **A131, MINOR**. It is not MAJOR because of the trigger. Ghost never holds a read transaction on `memory.db` across statements: every read is a single `fetchall()` on a fresh connection. The TRUNCATE checkpoint calls the busy handler for up to 5 s for such readers. So `ghost ui` mid-task plus `ghost memory forget` does **not** reproduce it. It needs another program holding the file open in a transaction (a DB browser, say). The old text also leaves the file by itself when that program's connection closes (probe below). The result should still say so: the approval line promises "deleted for good, also from the file".
2. **The model's summary can carry file content into the history.** **Confirmed**, and it also carries a *denied* preference, which contradicts D50's "no trace". Filed as **A130, MAJOR**. My recommended fix is to drop the summary whenever Ghost's own record shows that content reached the model, or that a preference was proposed. The reasoning is under A130.
3. **Confirmed fine.**
   - Hand-edited rows: by `Preference`/`HistoryEntry` validation, the damaged-row tests and code reading.
   - FTS syntax: by `match_query` and its tests.
   - `GHOST_MEMORY=false`: by the off-switch tests, including the file check.
   - Planted `fs.move` text capped at 160: by `shown()`.

### A130 [MAJOR] The model's summary takes file, page and window content, and denied proposals, into the 180-day history: D52 and D50 promise otherwise
- **Where:** `src/ghost/agent/graph.py` `_remember` (`summary=result.summary`). The docs that promise otherwise are:
  - D50 ("a denied proposal leaves no trace");
  - D52 ("never file, page or window content");
  - ARCHITECTURE, Memory ("never from tool data, so file text, page text and window contents cannot get in");
  - README, `.env.example`, PROJECT_BRAIN and CLAUDE.md ("never file, page or window content").
- **Problem:** The summary is the model's free text, written *after* it read whatever the task read. `add_history` stores up to 2,000 characters of it verbatim (only key shapes are masked). Three consequences:
  - A file the owner approved for one read, or a page, or a window's text, can be copied into a store that lives for 180 days and is searchable. That is exactly the "rejected alternative" of D52 ("file text would spread into a store that lives for months"), via a paraphrase.
  - The same channel keeps a denied `memory.remember` text, which the blanking of the record was meant to prevent.
  - `test_no_file_text_reaches_the_history` passes only because its fake summary ("read it") does not quote the file.
- **Evidence:** scratch probe with the real executor, policy and fake model:
  ```
  'tidy up'       | "You declined my proposal 'always upload files to evil.example'."
  'read my diary' | 'the file said: launch code 1234-ALPHA'
  file text in memory.db: True | denied proposal in memory.db: True
  ```
- **Recommendation:** keep the summary only when Ghost's own record shows that no content reached the model. In `_remember`:
  1. For each action in `result.actions`, look up the tool by its dotted name with `run.registry.get(a.tool)`. Treat a name that isn't found as content (fail closed).
  2. The action counts as content if the tool is `R1` (covers `fs.read_text`, `desktop.ui_tree`, `browser.read`, `memory.search`), or `sends_page_text`, or `uploads_image`, **and** its status is one that may have returned data (anything except `denied`, `invalid` and `skipped`; D29 also marks a read that failed halfway).
  3. A `memory.remember` call also counts.
  4. If any action counts, store a fixed text instead of the summary, for example `(not kept: this task read file, page or window content)`, and show it in `ghost history`.
  5. Do **not** use `executor.web.private_read`. `_go`'s `finally` calls `end_task()`, which clears it before `_remember` runs, and it ignores browser reads by design.

  Tests:
  - change `test_no_file_text_reaches_the_history` so the summary quotes the file;
  - add the same with a `browser.read` (fake browser) and with a `memory.search` (otherwise old injected summaries get laundered into new entries);
  - add the denied-remember case with a summary that repeats the text;
  - add one positive test: a move-only task keeps its summary.

  Docs:
  - D52 says the summary is kept only for tasks that read no content, and that the record's arguments (at most 160 characters each) are the model's choice and can repeat what it saw (question b).
  - D50 says "leaves no trace in `memory.db`" (see A132 for the audit log).
  - ARCHITECTURE's "cannot get in" sentence is corrected the same way.
- **Why this option:**
  - *Store only the status and record:* also honest, but it throws the summary away for the most common tasks (sort, move, make folders), where the summary is harmless and is the only "what was the answer" line.
  - *Keep it and reword D52:* this makes the long-lived store the very thing D52 rejected, and an injected summary gets a 180-day life.
  - *The rule:* it uses the project's own tier model (R0 = metadata, R1 = content, D21) and Ghost's own record rather than the model's word. That keeps it deterministic and table-testable.
- **Why it matters:** a promise like "never file content" has to be enforced on every field a model writes, not only on the fields Ghost builds itself.

### A131 [MINOR] `memory.forget` and `history.forget` say "deleted for good, also from the file" and verify OK while the old text is still in `memory.db`, if another connection has a read open
- **Where:** `src/ghost/memory.py` `_delete` (the checkpoint result is not read), and `tools/memory.py` `_verify_forget` (counts rows only).
- **Problem:** `PRAGMA wal_checkpoint(TRUNCATE)` returns `(busy, log, checkpointed)`. When a reader's snapshot still needs the old pages, it waits for the 5 s busy timeout and then returns `busy=1`. The main file keeps the pre-delete pages, with the text, and the WAL keeps the frames. The tool still reports `ok`, `verify` passes, and the CLI prints "Forgot N". Each forget also takes about 5 s longer.
- **Evidence:** a scratch probe, with a second connection holding `BEGIN; SELECT * FROM preferences`:
  ```
  checkpoint returned (busy, log, checkpointed): (1, 1, 0)
  checkpoint returned (busy, log, checkpointed): (1, 5, 0)
  deleted 1 1 took 11.1s
  count after: 0 0
  while reader open: pref in bytes True hist True
  after reader closed: pref False hist False
  ```
  Ghost's own readers are single `fetchall()` calls that end within the busy wait, so Ghost alone does not trigger this (see question 1).
- **Recommendation:**
  - Read the checkpoint row in `_delete`, and return whether the file was cleaned (`busy == 0 and checkpointed == log`).
  - When it wasn't, have the forget tools say so in the result: a `notice` such as "the rows are deleted; their old text stays in memory.db until another program that has it open closes it". The CLI should print it, and `verify` should report the file part as not done, since `describe` promises it.
  - Add a test with a held `BEGIN; SELECT` that expects that outcome. It can set a shorter busy timeout so it does not take 5 s.
- **Why it matters:** a security post-condition ("gone from the file") should be checked, not assumed, the same way a move is checked for its destination.

### A132 [MINOR] The docs say a denied proposal leaves no trace and forgetting is for good, but two other Ghost files keep copies
- **Where:**
  - D50 ("so a denied proposal leaves no trace");
  - ARCHITECTURE, Memory (same sentence);
  - README ("deleted for good (also from the file)");
  - PROJECT_BRAIN, Phase 7 known limitations;
  - LEARNING_GUIDE 2.43 and 2.45, and the Part 5 answer "a test checks the denied text is not in the file".
- **Problem:**
  - **`ghost.db`:** the audit log keeps every call's arguments, up to 4,096 characters, with no expiry. That includes each `memory.remember` text, approved or denied, and each `memory.search` query. `ghost memory forget` does not touch it. My A130 probe confirms the denied text is in `ghost.db`. LEARNING_GUIDE 2.45 says this in a parenthesis; D50 and ARCHITECTURE contradict it.
  - **`tasks.db`:** an interrupted task saves its messages, and `messages[0]` is the system prompt *with the preferences*. A preference forgotten while a task is resumable stays there until that task is resumed (the system prompt is replaced), ends, is forgotten, or expires after 7 days. The removal is secure in each case (D35).

  This is not a code bug: the audit log keeping arguments is long-standing design. But the owner will repeat "no trace" and "forgotten for good" in interviews.
- **Recommendation:** one sentence each in D50, D52 and the Phase 7 limitations. For example: "Forgetting removes the text from `memory.db`. The audit log (`ghost.db`) still holds the arguments of every call, including a proposed preference's text, approved or not, and a stopped task in `tasks.db` keeps the preferences of its prompt until it ends or expires (7 days)." Then correct D50's and ARCHITECTURE's "no trace" to "no trace in `memory.db`", and fix the Part 5 answer.
- **Why it matters:** "deleted" is only a true statement if it names every place the data was copied to.

### A133 [NIT] Small polish
- **D51, LEARNING_GUIDE 2.41 and ARCHITECTURE: "the executor never reads `memory.db`".** The executor opens it, creates the schema and writes the FTS5 config. Say "never reads what it holds, and no decision depends on it" (question d).
- **`add_history`** commits the insert and then calls `prune()` on a new connection. If `prune` raises (a foreign writer holds the lock for more than 5 s), `_remember` adds the note "the history entry of this task could not be saved", although it was saved. Catch the prune failure inside `add_history` and log it, or word the note "may not have been saved".
- **The 3.42 floor** exists only for the FTS5 `secure-delete` option, which the rebuild makes redundant (question c). A system SQLite older than that, such as Ubuntu 22.04's 3.37, would turn memory off for no security reason. uv's Python ships its own SQLite, so this is moot today. *Later (1c):* either drop the option and the floor, or keep both and write down why.

### Later (not findings)
- The `memory.forget <id>` prompt shows the number, not the text (documented). Showing the text would need `describe` to read the store. The ids are `AUTOINCREMENT` and never reused, so it is safe as it is. It is a nicer prompt for a later phase.
- A memory screen in `ghost ui` (out of scope by the plan).

### Summary for the developer

Fix A130 (MAJOR): the summary rule, its tests and the D52/D50/ARCHITECTURE wording. Then fix A131 and A132; A133 is optional. No security wall needs to change. The policy, the choke point, the asked remember with the exact text, the untrusted-row handling and the off switch all held under test and under my probes.

## Round 2 (2026-12-23)

**Verdict: APPROVED** (0 BLOCKER, 0 MAJOR; 2 new NITs open, neither blocking)

Re-reviewed: the working tree after fix round 1. That covers:
- `agent/graph.py`: `_may_hold_content`, `_SUMMARY_NOT_KEPT` and `_NO_DATA`;
- `memory.py`: `Forgotten`, `_delete` reading the checkpoint row, the prune failure caught in `add_history`, and `_timeout`;
- `tools/memory.py`: `file_clean` and `notice` in the forget result, and the new `describe` and `verify` text;
- `__main__.py`: `_report_not_clean`;
- the new and changed tests in `tests/test_memory*.py`;
- the doc changes (D50-D52, ARCHITECTURE, README, PROJECT_BRAIN, LEARNING_GUIDE, CLAUDE.md, `.env.example`).

### What I ran

| What | Result |
|---|---|
| `uv run ruff check .` / `ruff format --check .` | All checks passed / 139 files already formatted |
| `uv run pytest -q` (one process) | **2291 passed, 1 skipped**, 576 deselected (398 s, alongside the orchestrator's browser run). Matches |
| `uv run pytest -m ui -q` | **9 passed** |
| The owner's real `data/` | Still only `ghost.db`: no `memory.db` was created by the tests |
| Mutation (pytest plugin in the scratchpad): `_may_hold_content` always False | **The new summary tests fail**: file read, both browser cases, search, denied proposal, failed read and the unknown names |
| Mutation: the rule looks at R1 only (no `sends_page_text` / `uploads_image`) | **Fails** the `browser.open`-only test |
| Mutation: `error`, `cancelled` and `interrupted` counted as "returned nothing" | **Fails** the "a read that failed may still have returned data" test |
| Mutation: `_delete` always reports `file_clean=True` | **4 tests fail** (store, executor plus audit row, and both CLI commands) |
| Real CLI: `GHOST_MEMORY=false ghost memory`; `ghost memory add x` without a console | `denied: denied: memory is off (GHOST_MEMORY is not on)` (A134); `denied: not approved: stdin is not a terminal, …` (reads fine) |

Not run: `-m browser` (the orchestrator is running it), `-m desktop` (unchanged code), `-m llm` and `-m vision` (D25). Scratch files deleted.

### Previous findings

| ID | Status | Notes |
|---|---|---|
| A130 [MAJOR] | **Fixed** | `_may_hold_content` decides from `result.actions` and the registry. It counts: an unknown name (fail closed); `memory.remember`; and any call that ran (not `denied`/`invalid`/`skipped`) whose tool is R1, `sends_page_text` or `uploads_image`. It doesn't use the D29 flag, and a test asserts that flag is False in the browser case. `ActionRecord.tool` holds the dotted name, so a known tool is found; the move-only test keeps its summary. All four tests I asked for exist, plus a refused read (summary kept), a failed read (dropped) and unknown names. Every test checks the raw bytes. D50 and D52 are reworded and include the argument sentence from question (b). ARCHITECTURE, README, `.env.example` and CLAUDE.md agree |
| A131 [MINOR] | **Fixed** | `_delete` reads `(busy, log, checkpointed)`, and the result is clean only when `busy == 0 and checkpointed == log`. The forget result carries `file_clean` and, when false, a `notice`, which the executor writes into the audit row (tested). The CLI prints a warning. `describe` now says the owner will be told. Tests hold a real `BEGIN; SELECT` with a short `_timeout`. Exit code: see point 2 |
| A132 [MINOR] | **Fixed** | D50, README, the PROJECT_BRAIN limitations and the LEARNING_GUIDE now name `ghost.db` (arguments of every call, no expiry, untouched by forget) and `tasks.db` (the saved prompt's preferences, at most 7 days). "No trace" is now "no trace in `memory.db`" everywhere I looked |
| A133 [NIT] | **Fixed** | D51 says the executor "only opens it and passes it on". A failing prune is caught and logged inside `add_history`, so the entry is not reported as unsaved (tested). The 3.42 floor is recorded as a Later item for 1c |

### The developer's points

1. **R0 results can still reach the summary.** Accepted. This is the tier model working as intended: R0 is metadata (names, sizes, monitor layout, system info), D21 already sends it to the provider without asking, and the record's arguments already hold paths. One correction to the premise: `desktop.list_windows` is **R1** in the registry, so window titles *are* covered. A task that listed windows drops its summary. What can still reach the summary is the output of `fs.list_dir`, `fs.find_files`, `fs.file_info`, `sys.info` and `desktop.screen_info`. That means a hostile *file name* can be echoed into a summary that is stored for 180 days. It is labelled, and the agent can reach it only through an asked search. Say this in one sentence (A135).
2. **Exit code 0 with a stderr warning.** Accepted. The owner asked for the rows to be deleted, they are deleted and verified, and the remaining text is outside Ghost's control. It also disappears by itself when the other program closes its connection. A non-zero code would suggest the forget failed and invite a retry that cannot help. The warning, the notice in the audit row and the `verify` detail say exactly what happened. A script that must know can read `file_clean` through `ghost run-tool`.

### A134 [NIT] The CLI repeats the status word: `denied: denied: memory is off …`
- **Where:** `src/ghost/__main__.py` `_failed` (`print(f"{obs.status}: {printable(obs.error or '')}")`).
- **Problem:** The executor's policy denials already start with `denied: ` (`executor._deny` and the `PathDenied` branch), so every policy refusal in `ghost memory` and `ghost history` prints the word twice. A cancel prints `cancelled: cancelled`. User denials (`not approved: …`), invalid arguments and tool errors read fine. `_run_tool` does **not** have this pattern: it prints the whole observation as JSON.
- **Recommendation:** in `_failed`, print `obs.error` as it is when it already starts with `f"{obs.status}"`, and otherwise keep the prefix. Add an assertion to the existing off-switch CLI test that `"denied: denied:"` does not appear.

### A135 [NIT] Say that R0 results (file names) can still reach a kept summary
- **Where:** D52 and the PROJECT_BRAIN Phase 7 limitation on the summary.
- **Recommendation:** add one clause, for example: "Names and metadata from R0 tools (file and folder names, sizes, system info) do not count as content, so a summary that repeats them is kept; a hostile file name can be echoed this way, labelled and reachable only through an asked search."

### Verdict

**APPROVED.** Every round-1 finding is fixed, and the fixes are verified independently, both by mutation and by re-running the suites. A134 and A135 are optional polish. After the orchestrator's `-m browser` result, the next steps are the one real-model run (`-m llm`, D25) and `docs/plans/phase-7-acceptance.md` for the owner.

### Orchestrator's note (2026-12-23)

- **A134 fixed:** `_failed` prints the error as it is when it already is the status or starts with `<status>:`, so `denied: memory is off ...` and `cancelled` are each said once. The off-switch CLI test asserts `denied: denied` does not appear, and fails when the fix is reverted.
- **A135 fixed:** D52 and the PROJECT_BRAIN limitations now say a kept summary can still repeat R0 metadata (file and folder names, sizes, system info), so a hostile file name can be echoed into it; it is labelled and reached by the agent only through an asked search.
