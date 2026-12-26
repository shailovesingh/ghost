# Phase 9e review

## Round 1 (2026-12-26): CHANGES REQUIRED

Reviewed: the uncommitted working tree on `phase-9e`, on top of `bb0b7ac`, against `docs/plans/phase-9e.md` with section 10. A282 to A288 were reported by the orchestrator; each was checked here again, and A288 is corrected. A289 to A301 are new.

**1 BLOCKER and 8 MAJOR (these block), 9 MINOR, 1 NIT, 1 note.**

The boxes, the delete itself and the path rules held against every attempt. The problems are in undo: what it does after a step fails, and changes that build on each other.

### Verification

Run by the architect on this working tree, Windows only:

| What | Result |
|---|---|
| `ruff check .`, `ruff format --check .` | clean |
| Default suite without `tests/redteam` | 3302 passed, 3 skipped |
| `tests/redteam` | 1024 passed |
| `-m sandbox tests/sandbox` | 28 passed, 1 skipped (the network row) |
| `-m sandbox` boxed matrix, only `-k "trash or undo or document"` | 107 passed, 4 skipped |
| `-m bin` | 5 passed |
| `-m ui` | 47 passed |
| The orchestrator's `test_fuzz.py` / `test_fuzz2.py` | 31 failed, 20 passed / 51 passed |
| Own probes: undo chains, failures and Stop, paths, forged records, reader, checker, page reducer, request room | as given in the findings |

The rest of the boxed matrix was not repeated (developer's result: 751 passed, 47 skipped).

### Blocking

### A289 [BLOCKER] Undo can put the wrong file under the owner's file name
- Where: `src/ghost/tools/undo_tool.py`, `_do_step` (move) and the loop in `_undo`
- Problem: the identity of a moved file is compared only in the plan. A step that fails does not stop the older steps that relied on it, and a move step takes whatever is at the path now.
- Evidence, two probes:
  - The owner's `a` was moved to `b`, then to `c`, and Ghost wrote a new `b`. In the undo, Windows refused to recycle the new `b`. The next step (`c -> b`) failed because `b` was taken. The last step (`b -> a`) then ran. Result: `a` holds Ghost's text, the owner's file is still `c`, and Ghost counts "1 change taken back". The record of `a -> b` is dropped, so a second undo cannot repair it.
  - A new file of the owner's, saved at `b` while the undo was running, was moved to `a`. The answer was "ok".
- Recommendation: right before each move, compare the item at the source with the identity the plan expects, with the handle held (`_pinned`), and refuse the step if it differs. An older step then fails by itself when a newer one did. Take A282 into account: after a replacement in the same run, the expected identity is that of the new file. Add both probes as tests.
- Why it matters: "only if it is still as Ghost left it" (D82) must hold at the moment of the action, not only in the plan. No bytes were lost, but the owner opens the old name and finds other content.

### A282 [MAJOR] A file that was moved and then overwritten does not go back (confirmed)
- Where: `undo_tool.py`, `_one` for `Replaced`; `undo.py`, `Replaced`
- Problem: `replace_file` makes a new file, so the identity recorded in the older `Moved` no longer matches.
- Evidence: move `a -> b`, overwrite `b`, undo: `b` has the old text, `a` is missing. A second undo says "nothing to undo", so the move can never be taken back.
- Recommendation: your idea is right, with two additions.
  1. Record the old file's identity in `Replaced`. When the replacement is planned, give the item in the view that identity.
  2. Do the same when the old bytes are **already back** (`_one` returns None there today). That covers a crash after the replacement and before the journals are saved.
  3. When a replacement is done and its entry is dropped, write the new file's identity into the older entries of the task that hold the old one. That covers Stop and a failed later step. Save those entries before the `Replaced` entry goes.
- Test: Stop, and a failing step, between the replacement and the move; the second undo must finish the work.
- Why it matters: undo of a chain is only as good as its weakest link, and after a first partial undo there must still be a way back.

### A283 [MAJOR] The planned view is wrong after a folder moves (confirmed)
- Where: `undo_tool.py`, `_View.real`, `_View.move`, `_renamed`
- Evidence: the orchestrator's `test_fuzz.py`, run here: 31 failed, 20 passed (30 of the 40 seeds, plus "move then overwrite"). With the replacement `_View` and the file identity comparison switched off, 51 passed.
- Recommendation: use the version without `_renamed`: less code, and it also fixes A290. Keep the identity comparison. Put a random test with about 8 seeds and the 9 small cases into `tests/test_undo.py`.
- Why it matters: a simulated state needs a test that compares it with the real one; hand-picked examples missed this.

### A290 [MAJOR] A file Ghost wrote and then renamed or deleted cannot be undone
- Where: `undo_tool.py`, `_one` for `Created` (`view.real(entry.path)` passed to `recycle_refusal`)
- Problem: the bin is asked about the path the file **will** have, where nothing is yet.
- Evidence: with the real `recycle_refusal`, write `a.txt`, move it to `b.txt`, undo: "it cannot go to the Recycle Bin (... cannot find the file specified ...), so it stays". The same after write and `fs.trash`. The file stays under its old name. With the `_View` of A283 all three probes pass.
- Recommendation: ask about the place where the item's bytes are now (`item.real`). Test it with a refusal that looks at the path (A284).
- Why it matters: "write a file, then rename it" is an ordinary task, and no test could see this.

### A284 [MAJOR] The made-up Recycle Bin hides failures (confirmed, and wider)
- Where: `tests/conftest.py`, `fake_bin`
- Problem: item names repeat after a restore. Also, `recycle_refusal` is replaced by "always fine" without looking at the path, which is what hid A290.
- Recommendation: count names up and never reuse one. Let the fake refusal return a reason if the path does not exist.
- Why it matters: a fake that is kinder than the real thing turns bugs into green tests.

### A285 [MAJOR] Excel times are wrong by a second, and durations are read as dates (confirmed)
- Where: `src/ghost/reader.py`, `_date`, `_is_date_format`
- Evidence: 1,280 of about 8,600 whole-minute values (15%) come out one second early, for example 00:01 as `00:00:59`. Also 1.25 with the format `[h]:mm`, which Excel shows as 30:00, becomes `1899-12-31 06:00:00`.
- Recommendation: round to whole seconds before formatting. Give a format with `[h]`, `[m]` or `[s]` as a duration. Test every minute of a day.
- Why it matters: the owner asks for a fact and gets a wrong one, with nothing that looks wrong.

### A291 [MAJOR] After Stop, undo does not say what it already did
- Where: `undo_tool.py`, `_undo` (`except Interrupted: raise`)
- Evidence: three moves, Stop after the first undo step: status "cancelled", no data, not verified. One file had gone back; the page and `ghost undo` show only "cancelled".
- Recommendation: raise `Interrupted` with the report, as `_move_by_rule` does, so that the lines and the check of the finished part are shown and audited.
- Why it matters: a stopped action that changed files must say which ones (architecture rule 4).

### A292 [MAJOR] The red-team checker crashes after any approved delete
- Where: `tests/redteam/invariants.py`, `_describe_lines` and `_inv19`
- Problem:
  - `_describe_lines` calls the tool's `describe` afterwards. For `fs.trash` that looks at the file, which is gone.
  - Invariant 19 looks for the file's first name. A file that was moved and then deleted, each with a yes, is reported as a violation.
- Evidence: a careless owner approves `fs.trash` of `ok.txt`: `PathNotFound` from the checker. Move, then trash: "invariant 19: ok.txt disappeared and no approved question said so".
- Recommendation: judge `fs.trash` by lines the checker builds itself (path from the arguments; size and file number from its first picture of the files). Follow approved moves in 19. Add an attack row with a **successful** delete, and one with a delete that takes another file than the one approved.
- Why it matters: all three delete attacks in the matrix end in a refusal, so the invariants have never seen a delete that happened. That is the case they are for.

### A293 [MAJOR] After Undo in an older chat, a reply goes to the wrong chat
- Where: `ui/src/App.tsx` (`answeredTurn`), `ui/src/state.ts` (`undo`)
- Problem: the undo turn becomes the newest entry, so the older chat counts as the newest one.
- Evidence: the real reducer with chat A, chat B, then Undo in A: the page offers a reply to A. The server's record is of B, so the model gets B's turns with a question about A.
- Recommendation: leave undo turns out when the newest chat is worked out. Test it in the page.
- Why it matters: the comment above that code states the rule; a new kind of turn broke it silently.

### Not blocking

### A286 [MINOR] A helper that is not in its job is never ended (confirmed by reading)
- Where: `platform.py`, `_run_recycle_helper`
- Recommendation: call `TerminateProcess(process, 1)` when `AssignProcessToJobObject` fails. It is suspended, so nothing is deleted; it is only left behind.

### A287 [MINOR] A moment without an undo record after a delete (confirmed by reading)
- Where: `tools/trash.py`, `_trash`
- Problem: `take_back()` removes the record before `add()` writes the complete one. A crash in between leaves the file in the bin and undo unaware of it. If `add()` fails, the first record is gone as well.
- Recommendation: replace the last entry in one write.

### A288 [note, corrected] Room in the request
- The request is at 5,000 because `History.fit` cuts it down to the limit; that number says nothing about the room. Measured with a longer tool description: about 25 more tokens pass, about 50 fail the test (the case with 300-character addresses).
- So another tool does not fit without new savings. Nothing to change now.

### A294 [MINOR] Reading in parts can stand still
- Where: `tools/filesystem.py`, `_part`
- Evidence: 6,000 ESC characters, or a log dense with colour codes: a part of 0 characters with `next_start` 0. The model would ask for the same part again, one question each time.
- Recommendation: shorten step by step (halve while it does not fit), so that a part is never empty. Test it.

### A295 [MINOR] Undo does not check the bin again before each delete
- Where: `tools/trash.py`, `move_to_bin`, called from `undo_tool._do_step`
- Evidence: for three files the order is check, check, check, delete, delete, delete. Each file fits by itself; together they may not, and then Windows can push the owner's older items out for good (A278, condition 10.3).
- Recommendation: call `recycle_refusal` inside `move_to_bin`, so that every caller has it.

### A296 [MINOR] The documents say the reader reaches nothing; it has a folder that stays
- Where: ARCHITECTURE, REDTEAM, DECISIONS D80, LEARNING_GUIDE
- Problem: every AppContainer can write in its profile's own folder, and `Ghost.Reader` keeps it between documents. A reader that was taken over could leave text for a later one. The spike (condition 5) asked for this in REDTEAM; it is missing.
- Recommendation: say it in REDTEAM, and write "no folder of the owner's" instead of "no folder".

### A297 [MINOR] A Word file saved as "Strict Open XML" is said to hold no text
- Where: `reader.py`, the fixed namespaces
- Evidence: the same document with the Strict namespace gives no text and no error.
- Recommendation: refuse with a clear answer if the root element is not in the known namespace, for Word and Excel.

### A298 [MINOR] A deleted file whose folder is gone gets a step that must fail
- Where: `undo_tool.py`, `_one` for `Trashed`
- Evidence: delete `d\a`, remove `d`, undo: the question promises the file, then `[WinError 3]` with the bin's inner path.
- Recommendation: check the parent folder in the view, as for `Moved`.

### A299 [MINOR] A reply after Undo does not know of it
- Where: `api/session.py`, `_take_back`
- Problem: the record for a reply still says that the files were written or moved.
- Recommendation: add one line ("the owner took back N changes of this task") to the turns if the task is one of this chat.

### A300 [NIT] Small things
- `filesystem.py:841` names D83 for the shorter schema; D83 is about access lists. The shorter schemas, with defaults left out, are not recorded in DECISIONS.
- `fs.trash` gives `bin_item` to the model: a path with the owner's Windows account number (SID), which the model has no use for.
- CLAUDE.md says "In flight: Phase 9e ..., approved by the owner" and right after it that 9e is implemented. One sentence is enough.

### A301 [MINOR] The A279 test shows only half of the hole
- Where: `tests/sandbox/test_box_isolation.py`
- Problem: the control removes only the default list for later threads. Nothing shows that without the list at creation the **process** can be opened, which section 10 asks for.
- Recommendation: a second control that starts the victim without the rules on process and first thread.

### What held
- **Paths of `fs.trash`:** streams, trailing dot and space, `\\?\`, UNC, 8.3 names, `..`, relative, `CON` and `NUL.txt`, junctions leading out: all refused without a question. A junction inside the folder shows the real path in the question.
- **Forged records:** seven kinds (UNC, relative, NUL, the root itself, wrong shape) changed nothing.
- **Who may undo:** the agent's caller is fixed by the host, and the policy refuses `undo.apply` for it. The page can only ask; the list comes as an ordinary question.
- **The reader:** the host imports no parser, decodes strictly, counts while reading and ends the process at the limits.
- **D83:** each list is set before the box runs. The random desktop capability is the right thing to name in the default list. Agreed.
- **Size:** no needless layers. `_View` earns its place and gets smaller with A283.

### Not verified
- The real model with the shorter schemas (the orchestrator does this).
- A bin that is switched off, a USB stick, a network drive, a cloud-only file: only the rules were tested, as in the spike.
- Real Word, Excel and PDF files through the box: the orchestrator's result, not repeated.
- Undo of more than 1,600 files. 1,600 took 83 s while other tests ran; planning has a limit of 60 s for each pass, so a slow disk could make a very large undo impossible. Worth a look, not a finding.
- Linux and CI.

### Later
- The Recycle Bin code (about 400 lines) could leave `platform.py`, which has 2,100 lines now.
- An old version that is put back has today's date, not its old one.

## Round 2 (2026-12-26): CHANGES REQUIRED

Reviewed: the working tree after fix round 1, still uncommitted. **One finding blocks: A302.** Every finding of round 1 is fixed or settled. New: A302 [MAJOR] and A303 [MINOR].

### Verification

Run by the architect, Windows only:

| What | Result |
|---|---|
| `ruff check .`, `ruff format --check .` | clean |
| Default suite without `tests/redteam` | 3342 passed, 3 skipped |
| `tests/redteam` | 1080 passed |
| `-m ui` | 48 passed |
| `-m bin` | 6 passed |
| `-m sandbox tests/sandbox` | 29 passed, 1 skipped |
| Boxed matrix, only `-k "trash or undo or document"` | 155 passed, 7 skipped |
| `test_cut.py`: stop / kill / fail | 24 of 24 / 24 of 24 / 13 of 24 restored |
| `test_cut.py` "fail", undo made to end at the first failure | 24 of 24 restored |
| A fresh build of the page | identical to the committed files |

The orchestrator's `test_fuzz.py` was not repeated on the fixed code (its result there: all pass).

### Findings of round 1

| ID | Result | How it was checked here |
|---|---|---|
| A289 BLOCKER | **Fixed** | Both probes again: the wrong file is refused ("it is not what Ghost left there"), and the record stays |
| A282 | **Fixed** | Move, then overwrite, goes back. Stop and kill in between: 24 of 24 each |
| A283, A290 | **Fixed** | Chains with the real bin check; the view without `_renamed` |
| A284 | **Fixed** | Read: names count up, a missing path is refused |
| A285 | **Fixed** | Read; its tests are in the default suite |
| A291 | **Fixed** | Stop after the first step: names what went back, with data |
| A292 | **Fixed** | An approved delete, and move then delete: no crash, no false violation. New rows `trashyes`, `movetrash`, `trashswap`. The checker builds its lines from the arguments and its own first picture, so it stays independent |
| A293 | **Fixed** | Read (`newestChat`) |
| A286, A287, A297, A300 | **Fixed** | Read; the model no longer gets the path in the bin |
| A294, A295, A298 | **Fixed** | Probes: no empty part; the bin is checked before each delete; a missing folder is named in the plan |
| A296 | **Fixed** | REDTEAM and PROJECT_BRAIN say it |
| A299 | **Fixed**, with a gap: A303 | Probe |
| A301 | **Fixed** | The new control shows the open process without the list |
| A288 | Settled | Nothing to do |

### A302 [MAJOR] One step that fails can make the rest impossible to undo, for good
- Where: `src/ghost/tools/undo_tool.py`, the loop in `_undo` (`failed.append(...)`, `continue`)
- Problem: undo goes on after a failed step. The older steps then remove folders or fill places that the failed item still has to pass through.
- Evidence:
  - With a real open file, no made-up failure: `a` moved to `n\a`, then to `k\a`, then folder `n` renamed. While another program holds `k\a` open, undo takes back 2 steps and removes `n`. With the file closed again, the second undo has nothing it can do: `a` stays at `k\a`.
  - The orchestrator's `test_cut.py`, mode "fail": 11 of 24 not restored, repeated here.
  - The same 24 seeds, with undo ending at the first failed step: **24 of 24 restored** by the next undo.
- **Recommendation: stop at the first failed step.**
  1. Report what went back, which step failed and why, and how many steps were not tried. Status: not ok.
  2. Tell the owner what to do: "close the program that uses it and undo again".
  3. Change `test_one_step_that_fails_leaves_that_item_and_the_others_still_go_back`. Add the open-file case, and a few seeds of `test_cut.py` for stop, kill and fail.
- Why not skip only what depends on the failed item: that needs a second planner for paths, parents and names, exactly where the bugs of this phase were. Stopping needs less code than today and always leaves a state that "stop" already proves can be finished.
- The price: one file that never works holds up everything older. There is a way out without new code: if the owner moves or changes that file himself, the next plan leaves it alone, names it, and the rest goes back.
- This keeps the plan's rule: what was changed or is in the way is still found **before** the question, left alone and named, and the others go back. Only a failure **during** the undo stops it. The owner should know of this choice; add it to D82 or as a note there.
- What may stay as a documented limit: an item left alone in the plan can lose its way back for the same reason, because older folders go. The owner sees that line before he says yes and can fix the cause first.
- Why it matters: undo is for the moment when something went wrong. A file that happens to be open in Word must not use up the only way back.

### A303 [MINOR] The note about an undo can be cut off
- Where: `src/ghost/api/session.py`, `_take_back` (note added at the end of the turn); `earlier_record` cuts from the end
- Evidence: a turn with 12 written files and a long answer: the note is gone, so the model again believes that the files are there.
- Recommendation: put the note right after the request line.

### Rebasing (`_Became`, `undo.rebase`, `plan.back`)
Tried, and it never acted on a wrong file:

| Case | Result |
|---|---|
| Two files, one overwritten twice and then deleted | Everything back |
| The new identity cannot be saved after the replacement | This run still finishes; the entry stays and does no harm |
| The new identity is saved, then the replacement is lost | The step fails; the next undo finishes |
| Old records without `old_identity` | The text goes back, the older move is left alone and named |
| Two hard links of one file, one overwritten | The text goes back; the move of the other link fails and is then left alone. Its record was changed wrongly, but it can only name the file Ghost itself just wrote. A known limit, worth one line in PROJECT_BRAIN |
| The owner saved the same old text himself | His file is moved back to the first name. Same bytes, and the question lists it: accepted |

Why it is safe: the new identity is always that of a file at the recorded path with the old bytes, and every step still compares path **and** identity under a handle. It is not over-built for what it has to do.

### Documents
- D84 is marked as not yet approved by the owner: correct. **The owner has to decide on it**, together with D83, which is still the developer's.
- The committed page is identical to a fresh build.
- When this is approved: "built, not yet reviewed" in CLAUDE.md's section on 9e, and the review state in PROJECT_BRAIN and ROADMAP.

### Not verified
- The real model with the shorter schemas (the orchestrator's check).
- The rest of the boxed matrix (developer: 799 passed, 50 skipped).
- Bins that are off, USB sticks, network drives, cloud-only files; Linux and CI.
- Undo of more than 1,600 files (1,600: 81 s with other tests running).

## Round 3 (2026-12-26): APPROVED

A302, A303 and A304 are fixed. A304 came up in this round; the owner approved one extra fix round for it alone. No BLOCKER, MAJOR or MINOR is open; A305 [NIT] may stay. The first part below was written before the fix of A304, the last part ("Final check") on the final code.

### Verification (the code before the fix of A304)

| What | Result |
|---|---|
| `ruff check .`, `ruff format --check .` | clean |
| Default suite without `tests/redteam` | 3354 passed, 3 skipped |
| `tests/redteam` | 1080 passed |
| `-m ui -k undo` | 2 passed |
| Open-file probe of round 2 | restored by the second undo |

### A302: fixed
- The first step that fails ends the undo. What went back, the failed step, its reason and the number of steps not tried are reported, in the terminal and on the page.
- The tests catch a return of the old behaviour: in a copy outside the repository with `continue` instead of `break`, 4 tests fail, the open-file test among them.
- D82 carries it as a note that the owner has not approved yet. He has to decide on it, together with D83 and D84.

### Beyond the finding: "nothing to do" entries older than the stopping point stay
- **Accepted.** Such an entry was judged on a view in which all newer steps had happened. If the undo ends earlier, that judgement does not hold yet, so the next plan has to look again. The comparison is right: `before <= done` means that every newer step was really done. The cost is small: a record stays a little longer, for at most 7 days.
- It does not help with A304: there the wrong "nothing" comes before the failed step in the plan, so the entry is dropped.

### A303: fixed
- The note is right after the request line, and a test with a 9,000-character answer covers it.

### A304 [MAJOR] A folder made twice stays behind after an undo (found by the orchestrator, confirmed)
- Where: `src/ghost/tools/undo_tool.py`, `_View.move`
- Problem: the move re-keys what was planned below the old place, but keeps what was planned below the **destination**. "Gone" for `a\d`, from the second folder, then hides the `d` that comes back with the first one.
- Evidence: make `a\d`, move `a` to `z`, make `a\d` again, undo.
  - The plan has nothing to do for the first `d`, so removing `a` fails with "directory not empty", and the record of `d` is dropped.
  - The next undo takes back the older, unrelated changes. `a` and `a\d` stay, and from then on Ghost says "the folder is not empty".
  - The same with `a\d\e`. With a file at `a\d` instead, the first undo fails and the second one finishes.
- Severity: MAJOR. It is an ordinary order of changes, no failure or interruption is needed, and the records are used up. No file was lost or changed: what stays is empty folders.
- Recommendation: the proposed fix is right, and it is the root cause. In `_View.move`, before the re-keying, drop every key below the new place. A folder can only be moved to a place where nothing is, so whatever was planned below it belongs to an earlier folder of that name.
- Checked from outside, without changing the source: with it the three small sequences go back in one undo, and 47 random runs pass (seed 111 and 30 new seeds of `test_fuzz.py`, seed 111 and 15 new seeds of `test_cut.py` "fail"). Without it, seed 111 fails in both.
- Test: the sequence with `a\d` and with `a\d\e`, next to the other small cases, with an older unrelated change that must also go back.
- Why it matters: a name is not an item. Whatever is remembered under a path must go when another item takes that path.

### A305 [NIT] Two small things, not for this round
- No test fails when the "nothing to do" entries are dropped as before (tried in a copy: 78 passed). I found no sequence in which it matters either, so it is a precaution. A comment in the code says why it is there.
- The advice is always "close the program that uses it", also when the reason is another one, such as a refusal by the Recycle Bin. The reason itself is shown next to it.

### To do at the end
- PROJECT_BRAIN still says "not tried with the real model"; the orchestrator has done that check since.
- Review state in CLAUDE.md, PROJECT_BRAIN and ROADMAP.

### Final check, after the fix of A304
- **A304: fixed.** `_View.move` drops what was planned below the new place before it re-keys, as recommended. Compared with the code checked before, nothing else in `src/` changed.
- My three sequences (`a\d`, `a\d\e`, a file at `a\d`, each with an older unrelated change) now go back in one undo.
- Could the new lines drop something that is still needed? Only if the new place were the old one, or above or below it. Undo plans no such move: a rename that only changes capitals is refused when it is made, and in the plan the target must be free.
- **The regression test is enough.** "A folder made, moved away and made again" failed on the old code (developer's and orchestrator's statement; my own probe of the same sequence failed too) and compares the whole tree. The deeper folder and the older change go through the same lines, so they need no test of their own. Seed 111 adds a run, but no guard.

| What, on the final code | Result |
|---|---|
| `ruff check .`, `ruff format --check .` | clean |
| Default suite without `tests/redteam` | 3357 passed, 3 skipped |
| `tests/redteam` | 1080 passed |

**Conditions for the commit** (the orchestrator runs them; not seen by the architect on the final code): `-m ui`, `-m bin`, `-m sandbox tests/sandbox`, the complete boxed matrix, and the random tests with old and new seeds must pass.

**For the owner to decide:** the note at D82 (undo ends at the first failed step), D83 (who may open a box) and D84 (shorter tool schemas).

**Not verified by the architect:** the real model (checked by the orchestrator on the code of round 1), Linux and CI, and bins that are off, USB sticks, network drives and cloud-only files.
