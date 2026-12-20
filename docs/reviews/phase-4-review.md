# Phase 4 review: LangGraph, pause and resume, Stop hotkey

**Reviewer:** Principal Architect (`ghost-architect`)
**Plan:** [docs/plans/phase-4.md](../plans/phase-4.md) (approved 2026-12-19, D32–D37)
**Baseline:** `a0c3026`; all Phase 4 work is uncommitted on branch `phase-4`

Finding numbers continue from the Phase 2 review (last: A82). Not reviewed here: A16, A39, A81 and `docs/plans/phase-2b.md`.

## Round 1 (2026-12-20)

**Verdict: CHANGES REQUIRED** (0 BLOCKER, 3 MAJOR, 7 MINOR, 1 NIT)

**The security boundary held.** Neither a hijacked model nor a forged `tasks.db` ran an action without a new question in the same process. The three MAJOR findings are about something else: the final report can get lost, the Stop key can close someone else's program, and four safety rules have no test.

### What I ran

| Check | Result |
|---|---|
| `ruff check`, `ruff format --check` | clean |
| Default suite, in 7 groups | 1691 passed, 1 skipped |
| `-m desktop` (alone) | 23 passed, 1 skipped |
| `-m browser` | 416 passed, 4 skipped |
| Rule removal in scratch copies | 27 changes plus an unmodified control (244 passed); what survived and matters is in A85 |
| Six tasks at once on one new data folder, three rounds | 18 of 18 finished, every file moved once |
| Forged code in `tasks.db` (two JSON and two msgpack forms, in both tables) | nothing ran |

Not checked: a real-model run, the owner's acceptance, a power cut during a SQLite write, the hotkey with an elevated program in focus.

---

### A83 [MAJOR] A failure while tidying up loses the final report, or makes it false
- Where: `src/ghost/agent/graph.py:786-800` (`_go`) and `:838-842`; `src/ghost/agent/store.py:133` (`release`)
- Problem: the record of what Ghost did now exists only in `tasks.db`. Everything after the `try` in `_go` is unprotected, and so is the clean-up in `finally`. The Phase 3 loop kept the record in memory and always returned it. The docstring still promises that ("the record of what was done is always returned and printed").
- Evidence: each time, one approved move had really run.

  | What went wrong at the end | What the owner gets |
  |---|---|
  | Another program has the lock file open (`ghost tasks` does so briefly, a virus scanner can) | `PermissionError [WinError 32]`, no report, although the task had finished normally |
  | `tasks.db` is locked for more than 5 s | `OperationalError: database is locked`, no report |
  | Second Ctrl+C during the clean-up (I measured 30-75 ms) | `KeyboardInterrupt`, no report |
  | The saved state can't be read at the end | a report that says **"no tool was run"** and "0 model calls" |

- Recommendation:
  1. Keep the last state that a node returned in `_Run` (set it in `_Run.dump`). Build the result from it, not from `graph.get_state`. This also makes the record right when the save after `act` fails.
  2. Build the result first. Then run the clean-up in a `try` that catches `(Exception, KeyboardInterrupt)` and logs, as is already done for `end_task()`.
  3. `release` must tolerate an `OSError` when it deletes the lock file.
  4. Add a test for each row of the table.
- Why it matters: a missing report is bad, a report that denies a real change is worse. Clean-up must never be able to destroy the result.

### A84 [MAJOR] If the Stop key was taken, Ghost can close another program at the end of a task
- Where: `src/ghost/platform.py`, `StopHotkey.close`
- Problem: if the registration fails, the listener thread ends at once. `close()` still posts `WM_QUIT` to its thread id when the task ends, possibly minutes later. Windows reuses thread ids across all programs. `WM_QUIT` ends a program's message loop, usually without asking to save.
- Evidence: I registered the key twice, so the second registration failed ("already used by another program"). A second process of mine started threads until one got the old id, after about 1,200 threads. Then I called `close()` as `ghost do` does. The thread in the **other process** received message `0x12` (`WM_QUIT`). Repeated once, same result.
- Recommendation: in `close()`, post only if `thread.is_alive()`. While the thread lives, its id can't be reused. Add a default test with a faked `PostThreadMessageW`: after a failed registration nothing is posted.
- Why it matters: an id from the operating system is valid only as long as its object exists. It needs bad luck, but the cost is unsaved work in someone else's program, and the fix is one line.

### A85 [MAJOR] Four safety rules can be removed without any test failing
- Where: `tests/test_executor_halves.py`, `tests/test_agent_resume.py`, `tests/test_agent_kill_slow.py`
- Problem: plan section 8 requires that every rule is removed once and a test then fails. The code is right in all four cases, but nobody would notice if it broke.

  | Rule removed | Result | Proof that the rule matters |
  |---|---|---|
  | The serializer's allow-list (`allowed_msgpack_modules=True`) | all pass | a forged row in `tasks.db` then **ran a command** on `ghost resume` (CVE-2026-28277 type). Only pickle is tested |
  | A call that was approved and then cut off with Ctrl+C (`approved=1`, `cancelled`) is not repeated (`_audit_kind`) | all pass | a second Ctrl+C inside a move, then a resume: the same move is asked again |
  | `_commit` decides again for a held call that needed no answer (`elif prepared.held`) | all pass | a tool withdrawn during the pause still runs |
  | `durability="sync"` | all pass, also the slow-save tests | see the ruling on the repeat fix below |

  The time spent before a stop (`base_seconds`) is also untested. Without it, every resume gets a new 10 minutes.
  Some other removals also survived, but only because a second layer does the same job: the D29 mark in the state (rebuilt from the log), `valid_id` before the lookup, the WAL cut after a delete, the strict mode of `TaskState`, and `abandon` in the driver. The three hotkey tests that would notice a missing unregister are `-m desktop`. I don't ask for tests here.
- Recommendation: one small test for each. For the first, put msgpack extension data that names `os.system` with a harmless `echo` into the newest row, in `checkpoints` and in `writes`. For "sync", check that the save of one step has returned before the next node starts.
- Why it matters: a safety rule without a test survives only until the next refactoring.

### A86 [MINOR] With an older `tasks.db`, a move can run again after all (the suspected gap is real)
- Where: `graph.py:443-449`; the claims in DECISIONS D34 and in PROJECT_BRAIN ("Saves are synchronous and the audit log wins")
- Problem: skipped calls use up a number but have no audit row. If the model answers differently after an older copy is put back, the new call gets such an empty number. The earlier row is then never found.
- Evidence: first reply: a denied move and two skipped calls (1 to 3). Second reply: move `a -> b` as number 4, done. I put back the copy from before the first reply, and the source file too. The model now sent one call per reply. The same move was asked as number **2** and ran a second time. The log has an `ok` row under 4 and under 2.
- Reachable without an old copy? I found no way. Every step is on disk before the next one starts, so at most one step is missing, and the lookup finds that one. It takes a restored backup or a disk that loses confirmed writes. The owner is also asked again. Therefore MINOR.
- Recommendation: close it, documenting is not enough, because D34 says this "cannot" happen. When a task is resumed, compare the highest audited call number with the saved record. If it is greater than `len(actions) + 1`, refuse with "the saved state is older than the audit log". I tried it in a scratch copy (one query, one `if`): the case above is refused, and the 67 kill, sweep, slow-save and resume tests still pass.
- Why it matters: numbers identify a thing only if every number leaves a trace.

### A87 [MINOR] A prompt nobody answered still counts as a failed call and is shown as "denied by you"
- Where: `graph.py:634` (`failed_in_a_row`); `record.py`, `describe`
- Evidence: a task whose prompt stayed unanswered three times (one run, two resumes). On the third resume the owner was back, and the model listed one folder that doesn't exist. The task ended for good with "4 failed calls in a row". Separately, a prompt ended by the Stop key is recorded as `denied by you: not approved: cancelled`, also in the record that `ghost resume` shows.
- Recommendation: if `unanswered`, leave `failed_in_a_row` as it is and set the record to something like "not answered". Correct the expected text in the acceptance script, step 1.
- Why it matters: D36 says an unanswered prompt only interrupts a task. An absence must not use up its limits.

### A88 [MINOR] After a crash, a denied long batch is asked again
- Where: `graph.py:541-543` (`_from_audit`)
- Problem: the key for the repeat rule is built from the arguments in the audit log. Those are cut at 4,096 characters and redacted, so the key never matches the model's call.
- Evidence: a batch of 20 moves (8,311 characters) was denied, and the process died before the save. After the resume the model sent the same batch: Ghost asked again instead of stopping. The denial counter was right.
- Recommendation: when `behind=False` it is the same call, so use the key from `self._parts(call)`.
- Why it matters: a log is shortened for reading. Don't use it as an identity.

### A89 [MINOR] Values that the storage can't hold end a task or crash Ghost
- Where: `messages.py`, `FinishArgs.evidence`; `store.py`, `register`
- Evidence: `finish(outcome="failed", evidence=[10**30])` ends with "stopped by an unexpected error (TypeError)", and the model's answer is lost. A task text with a lone surrogate (`\ud800`) ends with an uncaught `UnicodeEncodeError` before the first step. Both worked in Phase 3.
- Recommendation: limit the evidence numbers to 64 bits in `FinishArgs`, so that the model gets a normal correction. Run the task text through `ghost.log.scrub` in `run_task`.
- Why it matters: a new storage format has its own limits, and the model is an untrusted source of values.

### A90 [MINOR] `ghost tasks` and the end of a resume trust fields from `tasks.db`
- Where: `__main__.py:298-303` and `:322`; `store.py`, `_lock_path`; `graph.py:744`
- Evidence, with a forged file:
  1. An id `../../planted/evil` in state `running`: `ghost tasks` created that folder and the file `evil.lock` outside the data folder.
  2. An id with `ESC[2J` and a time with `ESC[31m` are printed unescaped, by `tasks` and by `forget`.
  3. `final = {"resumable": true}` with the phase `prepare`: `ghost resume` ends with a `ValidationError` traceback. The plan says "can't be resumed", not a crash.
- Recommendation: have `TaskStore.all()` return only rows with a `valid_id`, pass the times through `printable`, and check `final` with `TaskResult` in `_Work`.
- Why it matters: the module itself says this file is not trusted. That must also hold for the small table. It takes someone who can already write to Ghost's folder, so MINOR.

### A91 [MINOR] `ghost tasks` says "No saved tasks" while expired text is still on the disk
- Where: `__main__.py:294-297`; the "after 7 days" statements in README, D35, R11, PROJECT_BRAIN and LEARNING_GUIDE
- Evidence: one task with an old date: the output is "No saved tasks.", the row and its text are still in the file. They are deleted only when the next `ghost do` or `ghost resume` starts. Whoever stops using Ghost keeps the text forever.
- Recommendation: let `ghost tasks` say "1 older task is waiting to be deleted: `ghost forget --all`", and write "at the next `ghost do` or `ghost resume` after 7 days" in the docs.
- Why it matters: a promise about deleting private text must be literally true.

### A92 [MINOR] Four statements in the docs are wrong
- PROJECT_BRAIN, table row "Agent (Phase 4)": "Tracing off by code (D36)" is **D32**.
- PROJECT_BRAIN, "A call cut off after it started": an answer prompt that was cut off is said to be "treated as unknown". The code asks again, which is right, and the paragraph "Saves are synchronous" says so too.
- DECISIONS D34: "an older or unsaved state cannot make a started action run again" is true only once A86 is fixed.
- LEARNING_GUIDE 2.22: "a forged state can at most make Ghost ask a question again". It can also reset the limits and the denials, and run reads that need no prompt. PROJECT_BRAIN describes this better ("wrong *shapes*, not wrong *values*").
- For the orchestrator: CLAUDE.md still names `agent/loop.py: run_task` and "Phase 4, next to be planned".
- Why it matters: the owner repeats these sentences in interviews.

### A93 [NIT] Dead and inconsistent state
- `TaskState.shown` is written, saved and put into the pause, but nothing reads it: the prompt comes from the executor's memory, as it should. Remove the field, so less text is stored.
- `resume_task` sets `text_only` back to 0, although D36 says the counters continue.

---

### My rulings on the open questions

**The fix for the repeated move is right.** Each half closes a different hole: the lookup in `prepare` covers a state that is too old, `durability="sync"` makes sure that at most one step is missing. With both removed, 6 of the 7 slow-save tests fail; with only the lookup removed, 4 fail. With only "sync" removed none fails (A85), but keep it: my answer in A86 depends on it.

| # | Question | Ruling |
|---|---|---|
| 1 | `_recover`, `cancelled` rows | Right. Approved and then `cancelled` counts as "may have run". Not approved and `cancelled` is asked again. Repeating an allowed read is fine. Open: A85, A88 |
| 2 | `hold`/`take`, deciding again | Right. The second has no test (A85) |
| 3 | State validation | Right for every form I tried, except `final` (A90) |
| 4 | `approve` back to `prepare` | Right, no endless loop |
| 5 | D29 rebuild | Right. A read with the status `denied` has read nothing: those tools check first and read afterwards |
| 6 | Worker thread | Right. The late answer goes nowhere, and the request is counted |
| 7 | Lock files | The lock is right, deleting the file is not (A83) |
| 8 | Hotkey thread | The callback is right, `close()` is not (A84) |
| 9 | Internal error not resumable | Sensible, see the question to the owner |
| 10 | Unanswered is no denial | Right for denials, not for the failure counter (A87) |
| 11 | Tests tied to the table layout | Acceptable. `uv.lock` pins the version, and a new layout makes the tests fail loudly |
| 12 | `_UNANSWERED` by text | Acceptable. A wrong guess can't run anything: it asks again or counts one denial too many |
| 13 | The current call is dropped once | Right. Looking first is cheaper than guessing |

**Plan conformance:** everything in scope is there, nothing from later phases. The five changed loop tests changed only for the reasons given. Tracing is really off: without the switch-off, two tests fail.

### Question to the owner

D36 lists "a crash" as resumable. The developer added that an unexpected internal error is **not** (it is in DECISIONS). I agree, because the saved state may be the cause. But it also covers a full disk or a locked database, and the task is then deleted. Please confirm it, since it goes beyond the wording you approved.

### Recommendation to the owner

Don't merge yet. A83, A84 and A85 need one fix round, and the fixes are small. A86 to A92 are worth doing in the same round. Run your acceptance and the real-model check after that, because A83 and A87 change what you will see.

## Round 2 (2026-12-20)

**Verdict: APPROVED** (A83 to A93 fixed; new: 1 MINOR, 2 NIT, none of them blocks the merge)

### What I ran

| Check | Result |
|---|---|
| `ruff check`, `ruff format --check` | clean |
| Default suite, in 7 groups | 1715 passed, 1 skipped |
| `-m desktop` (alone) | 23 passed, 1 skipped |
| `-m browser`, only `test_browser_live.py` | 25 passed |
| Rule removal in scratch copies | 25 changes plus an unmodified control (106 passed): 21 caught, the other 4 are in A95 |
| Random interruptions (see question 3) | 300 tasks, more than 1,000 interruptions, no wrong refusal, no call run twice |
| Ctrl+C at every single line after the end of the graph (see question 1) | table below |

Not checked: the rest of `-m browser` (`test_browser_probe.py`, not repeated since round 1; nothing it uses has changed), a real-model run, the owner's acceptance, a power cut, the hotkey with an elevated program.

### Status of the findings

| ID | Status | How I checked |
|---|---|---|
| A83 | **Fixed** | All four cases of round 1 give a true report. Without `run.last`, without the `except` in `_tidy` or without the tolerance in `release`, a test fails. What is left: A96 |
| A84 | **Fixed** | With the real Windows function and the key taken: nothing is posted. With an active key: one post, and the key is free again. The id reuse itself need not be repeated: a thread that is alive keeps its id, and only Ghost's own thread ends by this message |
| A85 | **Fixed** | Each of the five rules removed on its own: exactly the new test fails. The correction of the test that had checked nothing is right |
| A86 | **Fixed** | Case of round 1 is refused. One gap in the order of the checks: A94 |
| A87 | **Fixed** | Both halves, each with a test that fails without it |
| A88 | **Fixed** | |
| A89 | **Fixed** | |
| A90 | **Fixed** | Ignoring rows with an invalid id instead of deleting them is fine: Ghost didn't write them |
| A91 | **Fixed** | The docs now say when the deletion really happens |
| A92 | **Fixed** | All four statements |
| A93 | **Fixed** | No test for `text_only`: acceptable (A95) |

The stray empty lock file that can remain is harmless: it holds no text, and a new task never gets an id that is still listed.

### Your three questions

**1. Can a second Ctrl+C still lose the report? Yes, but the window is now tiny.** I raised `KeyboardInterrupt` at every line that Ghost runs between the end of the graph and the printed report:

| How the task ended | Time from the end to the report | Of which the report would be lost |
|---|---|---|
| Finished | 15 ms | 0.35 ms |
| Can be resumed | 23 ms | 0.4 ms |
| Unexpected error | 17 ms | 3.6 ms, almost all of it while the traceback is logged |

Closing the Stop key adds about 0.2 ms. All the slow steps (database, lock, browser) are covered, and those were the problem in round 1. What remains is building and formatting the text. **Acceptable:** for a task that can be resumed, `ghost resume` shows the record again, and the audit log has every action in all cases.

**2. Does `_Run.last` ever say less than what happened? No.** `prepare` writes the call down as `interrupted` ("it may have run partly or fully") before `act` starts. If `act` fails after the action and before its `dump`, exactly that line stays in the report. It can say too much (a call that was cut off at the prompt looks as if it might have run), but never too little.

**3. Can A86 refuse a legitimate resume? I found no way, neither by reasoning nor by trying.** A number is given out as `len(actions) + 1`, and the step is saved before the next call gets a number. So the log is at most one ahead. The test: 300 random tasks with one to three calls per reply, denials, unanswered prompts, invalid calls and rejected `finish` calls. The process died or got a Ctrl+C before and after every save, at the prompt, and before and after the move, again and again across up to 25 resumes, with different model answers each time. Nothing was refused as "older", and no call number was approved and run twice.

### Your change to the test (`OLDER` from 1-4 to 2-5)

**Right, and so is the behaviour.** The first save holds only the input. The fields of the state arrive with a second write that runs at the same time, so it is chance whether the kill leaves something to resume. I saw both: 8 of 8 kills left nothing in one run, 3 of 3 left a usable state in another. No model call and no action has happened at that point, so "run it again" is the right advice, and the resumed runs were right too. Your explanation of the earlier single failure fits. The test hides nothing: the case "nothing stored" has its own test.

There is one exception, and it comes from the old copy, not from the kill: A94.

### A94 [MINOR] An old copy from before the first step bypasses the check of A86
- Where: `src/ghost/agent/graph.py:906-931`
- Problem: the branch for "nothing was saved" comes before the comparison with the audit log. It deletes the task and advises "run it again".
- Evidence: I killed a task after its first move and put back a `tasks.db` that held only the task's row. Ghost answered "this task stopped before it saved a first step: it was deleted, run it again", although the audit log shows the move under this very task id.
- Why only MINOR: it takes a restored old copy, Ghost repeats nothing by itself, and a new task asks again.
- Recommendation: make the comparison first, and with nothing saved accept only 0 as the highest number. I tried it in a scratch copy: the case is refused with "older than the audit log", a real kill at the first save still works, and the resume and slow-save tests pass.
- Why it matters: "nothing was saved" and "nothing happened" are two different statements. The audit log knows the second one.

### A95 [NIT] Four small rules without a test
- `_quietly` around `end_task()` in `_go` (a Ctrl+C while the browser closes), `printable` for the time in `ghost tasks`, `text_only` continuing after a resume, and the exact limit of the A86 check on the loose side (`+ 4` instead of `+ 1` passes; the strict side is covered by the slow-save tests). The first is the one worth having.

### A96 [NIT] "Always" is slightly too strong
- The docstring of `run_task` ("always returned and printed") and PROJECT_BRAIN ("no clean-up step (…, a second Ctrl+C) can stop it"). True for the clean-up steps, not for the fraction of a millisecond in question 1. One half-sentence is enough: "a Ctrl+C in the last instant before printing can still suppress it; `ghost audit` has the record". Don't add code for this.

### Recommendation to the owner

Approved from my side. A94 is a change of a few lines with one test. I would do it before the commit, without another round. Then your acceptance and the real-model check are next. Still yours to decide: whether a task can be resumed after an unexpected internal error, which includes a full disk or a locked database (question of round 1).

## Round 3 (2026-12-20): the repeat rule (D24)

**Scope:** only the uncommitted change on top of `4ce6482` (looking again is no repeat once something has changed), approved by the owner.

**Verdict: APPROVED** (new: 1 MINOR, 1 NIT; neither blocks the commit)

### What I ran

| Check | Result |
|---|---|
| `ruff check`, `ruff format --check` | clean |
| Default suite, in 7 groups | 1728 passed, 1 skipped |
| Rule removal in scratch copies | 13 changes plus an unmodified control (170 passed): 10 caught, the other 3 are in A98 |
| Own probes against the old and the new `graph.py` | see question 1 and A97 |

Not checked: `-m desktop` and `-m browser` (nothing they use has changed) and the real model.

### A94 to A96 are closed

| ID | Status |
|---|---|
| A94 | **Fixed** in `4ce6482`. With the old order of the checks, its test fails |
| A95 | **Closed.** The Ctrl+C while the browser closes and `text_only` now have tests. Without the protection of `end_task()` the test run aborts. The other two small rules stay without one, that is fine |
| A96 | **Fixed**, the docstring names the exception |

### Your questions

**1. Can a model get more out of it than the other limits allow, or wear the owner down? No.** Two probes against both versions:

| Model's behaviour | Prompts before | Prompts now |
|---|---|---|
| 40 slightly different reads in one reply | 40 | 40 |
| The same approved read again and again, with a different move in between each time | 2 reads, 2 moves | 8 reads, 7 moves, then "15 model calls" |

The repeat rule never limited the number of prompts: a small change to the arguments was always enough. It stops a model that is stuck. The new rule also costs the model something: it needs a change that the owner approved before each new round. One "no" to a read still ends the task if that read comes again, even after a change (tested). The 3 denials, 15 model calls, tokens and time are untouched.

**2. Is "may have changed something" right? Almost.** `interrupted`, `cancelled`, an ordinary error, a verification that failed and calls recovered from the audit log are all right. "Internal error" is right too: a tool that crashes gets its own error text, so this one only comes from before the run. The one wrong case is A97.

**3. Do the new tests fail without the rule? Yes**, for every rule the log names: no reset, a reset for R2+ as well, unknown names, denied, invalid, and only `ok` counted.

**4. Docs:** D24 describes the decision correctly except for the sentence in A97. D36 correctly records the owner's answer. One addition for PROJECT_BRAIN and the acceptance script: "nothing changed in between" means nothing changed **by Ghost**. A page that goes on loading, or a file the owner adds, doesn't count.

### A97 [MINOR] A batch that stops half-way with "denied" counts as if nothing had changed
- Where: `src/ghost/agent/graph.py`, `_may_have_changed_something`; DECISIONS D24 ("a call that changed nothing (denied, …)")
- Problem: `denied` doesn't always mean "never ran". `fs.move_batch` also reports it when a path changed after the approval, and by then earlier moves are done. `browser.fill` can likewise be refused at the second field.
- Evidence: look, look, then a batch of two whose second move was refused while running. The first file had been moved, the status was `denied`, and the next look ended the task with "the model made the same call 3 times". That is the very case the owner wanted to get rid of, only rarer.
- Why only MINOR: it errs on the strict side. Nothing is repeated and nothing is asked too often.
- Recommendation: don't guess from status and error text, record the fact. `_commit` sets `prepared.ran = True` just before `_run`. `act` passes that on to `_finished`, and `_from_audit` passes `kind == "ran"`. The reset then depends only on `ran` and the risk tier, and `_may_have_changed_something` and `_BEFORE_RUNNING` disappear. I tried it in a scratch copy: the case above goes on, and 303 loop, resume, kill, security and executor tests pass. Add the case as a test and correct the sentence in D24.
- Why it matters: whether a tool was started is something the executor knows. Reading it back out of an error text breaks as soon as someone rewords the text.

### A98 [NIT] Untested and slightly inexact parts
- Three parts can be removed without a failing test: a change that ends with `error` resets the counters, the exception for `_BEFORE_RUNNING`, and `max(0, …)` in `prepare`. With A97 the second one is gone and the first gets its test.
- An invented name such as `fs.list_dir x` is treated as the read `fs.list_dir`, because `_reset_reads` cuts the key at the first space. Harmless: the policy denies every such call. No change needed.

### Recommendation to the owner

The rule does what you approved and opens nothing. A97 is small and makes the code shorter. I would include it in this commit, without another review round, and then start your acceptance.
