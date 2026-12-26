# Phase 9f review

## Round 1 (2026-12-26): CHANGES REQUIRED

Reviewed: the uncommitted working tree on `phase-9f`, on top of `2a12c0b`, against `docs/plans/phase-9f.md` (D85-D87). A316 and A317 were reported by the orchestrator; both are confirmed and sharpened here. A318 to A325 are new.

**3 MAJOR (these block), 3 MINOR, 4 NIT.**

The security part holds: nothing is approved in advance, no tool or box can make a schedule, and no chat text or private mark crosses between the open chat and a scheduled or resumed run. The problems are in keeping the result of a run: it can be lost, never updated, or hold text that the history leaves out.

### Verification

Run by the architect on this working tree, Windows only:

| What | Result |
|---|---|
| `ruff check .`, `ruff format --check .` | clean |
| Default suite (`tests/redteam` included) | 4560 passed, 3 skipped, run as six processes (4 x `tests`, 2 x `tests/redteam`: 1125 of them) |
| `-m ui tests/test_ui_live.py` | 29 passed |
| Own probes (8, outside the repository, made-up data) | results quoted below |
| `git status` of `security/`, `executor.py`, `agent/`, `tools/` | no change, as the plan asked |

Not run here: `-m sandbox` (the developer's and the orchestrator's results are taken as reported), the real model and real sites (D25).

### Findings

### A316 [MAJOR] After a kill, the schedule never learns how its run ended
- Where: `src/ghost/api/session.py`: `_lists` (the `waiting` flag), `_still_waiting`, `_keep_result`
- Problem: confirmed. `run.task_id` is written only when a run returns. After a kill, `_still_waiting` finds the task by its text, but the other two places need the id.
- Evidence: probe. After the restart: 1 task waiting, but the schedule's run is `status: started, waiting: false`. After Resume the task ends `done`, and the file still says `status='started' report='' task_id=''`.
- Sharpened: the match by text is also too wide. A run left at `started` plus any later saved task with the same words (typed by the owner, or of a second schedule) makes `_still_waiting` true. Probe: the next run was skipped with "Its last run still waits for you", although that run was gone.
- Recommendation: do not copy the text rule to three places. Find the id **once** and save it: for a run that is `started`, has no id and is not running now, look for a saved task with the same text that was created at or after `run.at` (the store's times are UTC, `run.at` is local), and write its id into `run.task_id`. If there is none, set the status to something true, such as "interrupted". Then all three places match by id only. Tests: kill, restart, `waiting` is true, Resume, the result is kept; and an unrelated task with the same words does not cause a skip.
- Why it matters: when one fact is worked out in three places, they will disagree; write it down once.

### A317 [MAJOR] The kept result holds private text that the history leaves out on purpose
- Where: `src/ghost/api/session.py`, `_keep_result`
- Problem: confirmed. The report is saved with the model's summary, also after a private read. The comment says "like the history", but only the action lines are treated that way.
- Evidence: probe. A scheduled task read a file with a made-up PIN after a yes; the PIN is then in clear text in `data/schedules.json`.
- Recommendation: replace the summary with `ending.SUMMARY_NOT_KEPT` when `result.private or may_hold_content(self._registry, result.actions)`. Both functions exist. Use both conditions: `private` also covers what the action list may not show. Correct the known limit in PROJECT_BRAIN, and test that the file does not hold the text.
- Ruling on the two questions: **`GHOST_MEMORY=false`** needs nothing more. The plan promises the kept result as part of schedules, not of memory, and after this fix it holds only Ghost's own record and a summary made from names. **`ghost history forget`** need not reach it either, but the docs must say that the last result stays with the schedule until the next run or until the schedule is deleted. Something small is lost: an owner who says yes and then closes the tab does not find the summary later. That is the same price as in the history, and the right one.
- Why it matters: a privacy rule has to hold for every copy of the data, not only for the first place it was written for.

### A318 [MAJOR] One refused file replacement loses a result for good, or a start
- Where: `src/ghost/schedules.py`, `save`; `src/ghost/api/session.py`, `_keep_result`, `_start_schedule`
- Problem: Windows refuses `os.replace` while another program (antivirus, indexer, backup) has the target open. `save` tries once. In `_keep_result` the failure is only logged, so the result is gone and the run stays `started` for ever, with nothing on the page. For Run now, nothing starts, but the audit log already has `schedules.start`.
- Evidence: probes that hold the file open for a moment. Result: `LOST status='started' report=''`. Run now: "could not save the schedules: [WinError 5] Access is denied", nothing launched, audit `['schedules.start']`. The repository met this before: `services/store.py: _replace` retries for about 2 s for exactly this reason (A237).
- **The flake:** this is the most likely cause of the one failure of `test_a_schedule_is_made_run_resumed_and_deleted_in_the_page`. The test saves the file three times within about two seconds (add, start, result). If the second or third save is refused, "waits for you" never appears, and the test server has no timer that would send the lists again: a 30 s wait that fails. This is not proven: 4000 quick saves in a temporary folder gave no refusal here, so it is rare on this machine. A second candidate with the same symptom is a failed read of `index.db` in `_lists`, which sends an empty list. The log of a future failure tells them apart ("could not save the schedules" or "the list of saved tasks could not be read").
- Recommendation: use the patient replacement in `schedules.save` (share `_replace`, do not copy it). If the result still cannot be saved, tell the page. Test: a handle held open for a moment, and the result is kept.
- Why it matters: on Windows a file that nobody is using can still be busy, so a write that must not be lost needs a retry.

### A319 [MINOR] An error while a run is being finished leaves the session "running" for good
- Where: `src/ghost/api/session.py`, `_work`
- Problem: the comment says "nothing above may leave the session running for good", but the `try/finally` covers only `_keep_result`. `turn_text`, `_result_message`, `_turn_ids.index` and `undo.has_changes` come before it. If `_keep_result` itself raises something other than `ScheduleError`, the flags are reset, but the lists and the status are not sent, and the page stays at "running".
- Evidence: probe with an injected error in `has_changes`: the thread is dead and `session.running` is `True`; every later task, resume and scheduled run is refused until Ghost is restarted. I found no natural way to raise there today. The gap is older than 9f, but now runs also start with nobody there to see it.
- Recommendation: put the whole block in one `try/finally` that always resets the four fields and sends the status. Test with one injected error.
- Why it matters: a clean-up guarantee is worth only as much as the lines it encloses.

### A320 [MINOR] An impossible `last` passes the check of the file and makes the page unusable
- Where: `src/ghost/schedules.py`, `Schedule.last`, `next_run`
- Problem: `last` is checked by its shape only. `2026-99-99` makes `next_run` raise `ValueError`, `9999-12-31` raises `OverflowError`. `_lists` runs inside `attach`, so no page can connect any more, and the timer fails at every look.
- Evidence: probe: `read` gives one schedule and no warning; the page's connection fails with `ValueError: month must be in 1..12`, or `OverflowError`. The plan says that a damaged file means no schedule runs, with a note.
- Recommendation: check `last` with `date.fromisoformat` in the validator, as `since` is, and make `next_run` safe at the end of the calendar. Add both values to `test_a_damaged_file_runs_nothing_and_is_never_written_over`.
- Why it matters: check what a value means where it is read, or the first user of it becomes the check.

### A321 [MINOR] Delete on the page does not say when old file versions stay
- Where: `src/ghost/api/session.py`, `_delete_task`; `src/ghost/agent/store.py`, `forget_tasks` (unchanged)
- Problem: the plan says Delete does what `ghost forget` does. `forget_tasks` ignores the answer of `undo.forget`, so the console command checks afterwards for backups that could not be deleted and says so (A175). The page does not: the task disappears from the list, and the owner believes the old text is gone.
- Evidence: reading; compare `__main__._forget`, the part marked A175.
- Recommendation: after a deletion, check `undo.tasks_with_backups` for the id and send a notice. It needs no change in `agent/`.
- Why it matters: "deleted" is a promise, so a deletion that was not complete must say so.

### A322 [NIT] A refused start takes the reply away from the open chat
- Where: `ui/src/state.ts`, `started`, `newestChat`
- Problem: if the owner sends a **new** task just as a scheduled run begins, the refused turn becomes the newest chat. The chat before it no longer offers a reply, although the server still holds it. In the opposite order (the run has already ended when the server reads `start`), the page marks the task "Not started" and then shows it again as "Task started from another window". From reading the reducer, not reproduced.
- Recommendation: do not count a turn that was refused this way in `newestChat`. The second case is too rare for code.

### A323 [NIT] 02:00 on the day summer time begins is missed, not run
- Where: `src/ghost/schedules.py`, `due`; `docs/LEARNING_GUIDE.md`
- Evidence: `due` for 02:00 at 03:00:10 on 2027-03-28 gives `missed = True`. Times after 02:00 run, up to an hour late. The guide says "found a few minutes late and still runs".
- Recommendation: correct the sentence. No code: this is one minute of one night a year, and the page offers Run now.

### A324 [NIT] Looking at the list can make a `ghost resume` fail
- Where: `src/ghost/api/session.py`, `_waiting_tasks` through `store.is_running`
- Problem: for each crashed task the lock is taken for a moment at every look (every 15 s). A resume that asks for the same lock at that moment is told "running in another Ghost process". A new task is not affected: it takes its lock before it is in the list.
- Recommendation: accept it, with a one-line comment. Trying again works, and nothing is lost.

### A325 [NIT] The question of a Run now does not come forward
- Where: `ui/src/state.ts`, `approval`
- Problem: Run now is the owner's own click, like Resume, but its question is treated like that of an unwatched run.
- Recommendation: optional. The bar "Ghost is paused until you answer its request", with Review request, is visible on the Schedules page too.

### What was asked, and what holds

- **Chat text and the private mark, both directions:** no leak. A run with `started` set and `in_chat` false touches none of `_turns`, `_turn_ids`, `_private`; it gets no `earlier`, and its `private` is its own (from `index.db` and the audit log). A resumed turn of the open chat replaces its own entry and can only add the mark. `_turn_ids` cannot change during a run, because every `start` is refused.
- **`start` against a scheduled run:** a reply cannot reach the wrong chat. The server does not clear `_turns` when it refuses, but the page offers a reply only under a turn that has a result, in the newest chat. A refused new task has no result, so the next message there is sent as a new chat, which clears the record. A refused reply stays in its own chat, which is the one the server holds. Only A322 remains.
- **A page that connects during a run:** correct. `started` comes before the status, and a new page has no turns to mix it with. The page never reconnects by itself.
- **`tick()` and the lock:** acceptable. The timer has its own thread, Stop takes no lock, and the work is small. A locked `index.db` can hold the server's loop for some seconds, as other messages could before.
- **`due`, `next_run`, off and on:** correct apart from A320 and A323. Forgetting `last` when a schedule is switched on is safe, because `since` is set to now, so a time that already passed is not due. Only a clock set back **before** the switch brings the day again, and that is the documented way out.
- **Two `ghost ui`:** the lock works and is taken over when the first ends. A scheduled task resumed in the second one, or with `ghost resume`, does not update its schedule: note it as a known limit.
- **Audit rows without a task id:** nothing counts them. `storage.py` selects by task id, undo uses its own journals, and the invariants look at rows of the agent.
- **A scheduled question that does not come to the front:** acceptable, and it follows the plan ("it never changes the chat the owner has open"). The tab title, the status, the sidebar and the bar with Review request show it on every page.
- **UI rules:** no inline style, no `innerHTML`, no Markdown; requests and reports are text.
- **Invariant 21** fails when it is broken on purpose, and the red-team rows use the real session and timer tick.
- **Docs:** marked built and not accepted. To correct: the PROJECT_BRAIN limit (A317), the guide's sentence (A323), and "not tried with the real model", which the orchestrator has done since.
- **Over-engineering:** little to cut. In `_schedule` and `_run_due` an open sign-in already counts as busy, so there `_close_dialogs` only clears the two pending questions. Leave it.

### Strengths

`due()` is a pure function with the clock as a parameter, so sleep, clock changes and lateness are tested without waiting. The start is saved before the run. `ghost resume` and the button share one function, and nothing in the trusted core had to change.

### Recommendation to the owner

One fix round. A316 to A318 are small changes in two files. Fix A319 to A321 in the same round, because they are in the same functions; the NITs are optional.

## Fix round 1 (developer, 2026-12-26)

| Finding | Status | What changed |
|---|---|---|
| A316 | fixed | `UiSession._adopt` looks once for the saved task of a run that is "started", has no id and is not the one running: same text, created not before `run.at` (converted to UTC), not expired, not locked, not another schedule's. The id is written into the schedule; the run becomes "interrupted" either way (also when a task is found; the page shows "waits for you" from the id). `_still_waiting` and `_keep_result` match by id only; if the list cannot be read, the schedule still does not pile up. |
| A317 | fixed | The kept report has `SUMMARY_NOT_KEPT` in place of the summary when `result.private or may_hold_content(...)`; the history's rule is reused. |
| A318 | fixed | `_replace` moved to `platform.replace_file`, used by `services/store.py` and `schedules.py`. A save that still fails is shown as a notice (result of a run, timer, page lists). |
| A319 | fixed | Everything after the launch is inside one `try/finally` that resets `_running`, `_cancel`, `_approver`, `_started` and sends the lists and the status. |
| A320 | fixed | `last`, `date`, `since` and `run.at` must be real, without zone where a time, and in the years 1971-9998; else the file is "damaged". |
| A321 | fixed | After a delete, old versions that are still there are reported ("COULD NOT delete the kept old versions ..."). |
| A322 | fixed | A refused task is marked `refused` and does not count in `newestChat`. |
| A323 | fixed | The guide's sentence, and a test for 02:00 (missed). |
| A324 | fixed | Comment at `is_running`. |
| A325 | fixed | `StartedMsg.kind` has `run_now`; its question comes to the front, a timed run's does not. |

Each fix has a test; for A316-A321 and A325 (server) the test was run with the fix taken out and failed, as did the two page tests (A322, A325). The A323 test is new coverage of unchanged behaviour. Docs corrected, including the real-model trial by the orchestrator.

Verification: ruff check and format check clean; default suite 4574 passed, 3 skipped (run twice); `-m ui` 51 passed; `-m sandbox tests/sandbox` 29 passed, 1 skipped.

The page test `test_a_schedule_is_made_run_resumed_and_deleted_in_the_page`, 20 times after the A318 fix: **19 passed, 1 failed** (run 12, while the default suite was running on the same machine: no approval card within 30 s after Resume). About 60 further runs with the page's text and the session's state printed on failure, part of them under load, all passed, so the **cause is not known**. It is after the point where the result was saved, so it does not look like A318. One candidate is A324's brief lock; this is not shown.

## Round 2 (2026-12-26): APPROVED

**A316 to A325 are fixed. Open: 2 new MINOR (A327, A328) and A326 as a known NIT.** The two MINOR are a few lines each; fix them before the commit. They need no third round if the orchestrator checks them against the text below.

### Verification

Targeted, on this working tree (the orchestrator runs the full suites on the same tree, so I did not):

| What | Result |
|---|---|
| `ruff check .`, `ruff format --check .` | clean |
| `test_ui_schedules.py`, `test_schedules.py` and the service, sign-in and MCP tests | 345 passed |
| Own probes, outside the repository | results quoted below |
| `git diff` of `security/`, `executor.py`, `agent/`, `tools/` | still no change |

### The earlier findings

| Finding | Ruling |
|---|---|
| A316 | Fixed. The id is found once and saved, and then only the id counts. One rest: A327 |
| A317 | Fixed. The history's own rule is reused, with both conditions |
| A318 | Fixed. Probe with the file really held open: held for 0.5 s, saved after 0.51 s; held for good, an error after 2.05 s, the old file intact and no temporary file left. The move to `platform.replace_file` changed nothing for the connections |
| A319 | Fixed for the session itself. One rest on the page: A327 |
| A320 | Fixed for `last`. The upper year is too high for `run.at`: A327 |
| A321 | Fixed, but the advice in the message is wrong: A328 |
| A322, A323, A324, A325 | Fixed |

### A327 [MINOR] `_adopt` lets an `OSError` through, and then the page cannot connect
- Where: `src/ghost/api/session.py`, `_adopt` (`except sqlite3.Error`); `src/ghost/schedules.py`, `_year`
- Problem: two ways to the same result, both only while a cut-off run is still to be looked for.
  1. `is_running` opens the task's lock file. If another program holds that file, `open` raises `PermissionError`. `_waiting_tasks` catches it, `_adopt` does not.
  2. Windows cannot convert a local time after the year 3000 to UTC, and `_year` allows up to 9998. This needs a damaged file, but then it does not go away by itself.
- Evidence: probes. Lock file held: the page's connection fails with `PermissionError`. `run.at` in 3500 or 9998: it fails with `OSError(22, 'Invalid argument')`; 2999 and 3000 convert. With such an error injected into `_adopt` at the end of a task, the session is free again, but the page never gets the last status and stays at "running", because `_lists` comes before it in the `finally` of `_work`.
- Recommendation: catch `(sqlite3.Error, OSError)` in `_adopt`, and allow years below 3000 in `_year`. Tests: a refused lock file, and a `run.at` in 3500 is "damaged".
- Why it matters: the same call needs the same error handling in every place that makes it.

### A328 [MINOR] The advice after an incomplete deletion does not delete anything
- Where: `src/ghost/api/session.py`, `_delete_task`: "Close what has them open, then run: ghost tasks"
- Problem: `ghost tasks` only lists. The owner runs it, reads "No saved tasks" and believes that the old text is gone. It stays until it expires after 7 days.
- Evidence: reading `__main__._tasks` (no deletion) and `__main__._forget`, which does delete the undo records of a task that is no longer saved.
- Recommendation: name the command that works: `ghost forget <task id>`, with the id. Check that text in the test of A321.
- Why it matters: a wrong instruction about deleting private text is worse than none.

### A326 [NIT, may stay open] Once, no question after Resume in the page test
Judged from the code:

- **No race of ours in that test.** The test server has no timer. Every look at a lock (`_waiting_tasks`, `_adopt`) runs under the session's lock and only for a task whose state is "running"; this one is "resumable", and `_adopt` has nothing to look for, because the result was saved. The first run lets go of its lock before its result reaches the page.
- **The lock-file guess fits in part.** A scanner that holds the file would normally make `open` fail with `PermissionError`, not `TaskBusy`. The page would then say "The task could not run", not "running in another Ghost process". A held or briefly unreadable `tasks.db` or `index.db` would also end the resume with a message. None of this is shown.
- **In real use** the timer can take the lock of a crashed task for an instant (A324). That gives `TaskBusy` with a clear text.
- **Harmless as far as the code shows:** each of these ends before an action starts, the saved task stays, and a second click works. Nothing is approved or repeated.

It may stay open as a known nit, because the test now prints the page and the log. If it fails again, read that output before changing anything. Do not add a retry to the test: it would hide the cause.

### What was asked about `_adopt`

- **When it runs:** before a change, at every look of the timer, and before the lists are sent, always by the Ghost that holds the schedules' lock. The run in progress is left out by `_of`, which is reset together with `_running`.
- **UTC and local time:** correct. Both sides are cut to whole seconds and have the same form. In the repeated hour of winter time the earlier of the two moments is taken, so the search can only be an hour too wide, never too narrow.
- **A task running in another process** is not taken, and the run is then "interrupted" for good. If that task stops again, the schedule does not know it and the next run is not skipped. This is the documented limit of `ghost resume`; nothing runs unasked.
- **Expired tasks and those of another schedule** are left out.
- **A `ghost do` with the same words** can be taken only if it was made after the run was cut off and before the next `ghost ui`, and only if the run left no saved task of its own (the oldest match wins). It is the same request, so at worst one run is skipped until the owner resumes or deletes it.
- **A save that keeps failing** can hold the session's lock for about 4 s at a look (two tries of 2 s). Acceptable: Stop does not need the lock.

`run_now` in `state.ts` is right: a chat of its own, its question comes forward, and it does not count as the newest chat. I found nothing that worked before and is broken now.

**Later:** `folders.py` still replaces its file in one try, as before 9f. It could use `platform.replace_file` too.

### Recommendation to the owner

Approve after A327 and A328 are fixed and the orchestrator's full runs are green. Then do the test of section 8 of the plan.

### After round 2 (orchestrator)

- **A327, fixed:** `_adopt` catches `(sqlite3.Error, OSError)`; years must be below 3000. Tests: `test_a_held_lock_file_stops_neither_the_page_nor_the_end_of_a_task` and a row with the year 3001 in the damaged-file table. Both fail without the fix.
- **A328, fixed:** the message names `ghost forget <task id>`; the A321 test checks it.
- **A326** stays open as a nit; the test prints the page and the log if it fails again.
- **After the owner's first test (2026-12-26), page only, not reviewed by the architect:** "Waiting for you" moved from the start screen to a sidebar entry with a count, and a stopped task's reason is one short sentence there (`_short_reason`).
