# Phase 9a review: write files, and choose folders

## Round 1 (2026-12-24)

**Verdict: CHANGES REQUIRED** (0 BLOCKER, 3 MAJOR, 8 MINOR)

Reviewed: the uncommitted work on `phase-9a` against `9c40e35`, the plan `docs/plans/phase-9a.md`, and the orchestrator's fixes A167-A169.

I found no way to write without a question, outside the folders, into Ghost's data folder or into an autorun place, and no way for the model or the box to add a folder. No old file text reached the model, the box, an observation, an error or the audit log.

### Verification

- `ruff check .` clean, `ruff format --check .` clean (run in the repository).
- The full suites were run by the orchestrator (3036 passed, 2 skipped; `-m ui` 19; `-m sandbox tests/sandbox` 15 and 1 skipped) and were not repeated.
- Own runs, in a copy outside the repository: the six test files closest to the change, 383 passed, 2 skipped; 41 mutations of the source (29 caught, 12 not; see A171); attack scripts for the findings below.

### Findings

### A170 [MAJOR] The diff of a replacement can hang Ghost for minutes, and Stop does not end it
- Where: `src/ghost/tools/filesystem.py` `_changes` (`difflib.unified_diff`), called by `describe` in `executor._prepare` and again in `executor._commit`.
- Problem: `difflib` is quadratic on repeated lines. The old file may be 1 MiB, the model chooses the new text, and nothing bounds the work. `describe` has no cancel token and no deadline, so neither Stop nor the task time limit is seen until it returns. It runs twice: before the question, and again after the yes. If the diff turns out longer than the text, all the work is thrown away.
- Evidence: old file 280,000 short lines (120 different ones), 925,000 bytes; new text 5,400 lines, 16,650 bytes (about what one answer can hold): **91.7 s** for one diff. A 1.3 MB file (just over the limit): 440 s. Through the executor, with Stop pressed after 1 s, the call returned `cancelled` after **135.6 s**. A random file of 350,000 two-digit lines took 11.8 s.
- Recommendation: bound the work before starting it. For example, diff only when the two line counts are small (a product limit, or old text of at most 64-128 KiB), otherwise show only the counts, computed with `collections.Counter`. Cut the common start and end first. Test the worst allowed case against a time limit.
- Why it matters: a prompt builder that reads untrusted input needs a limit on work, not only on size; otherwise Stop, a safety control, stops working.

### A171 [MAJOR] Important walls and promises can be removed and no test fails
- Where: `tests/test_write_files.py`, `tests/test_folders.py`, `tests/test_llm.py`.
- Evidence: each of these was removed in a copy, and `test_write_files`, `test_folders`, `test_paths`, `test_llm`, `test_agent_messages` and `test_executor` still passed (the two marked * also with the CLI, resume, token and UI tests):
  1. `undo.expire(...)` in `__main__._forget_expired` *: old versions of private files would be kept for ever.
  2. `answer_room(...)` in `LLM.chat`, replaced by a fixed 4,096 *: large requests would break the minute limit. Only the function is tested, not its use.
  3. `_confirm_opened` in `_old_file`: the R5 check on the file that is read into the prompt and the backup.
  4. `check_raw(str(real))` in `folders.check`: the only refusal of a mapped network drive. (It works: `subst Q: \\localhost\c$\Users\Public` was refused. Only the raw `\\server` form is tested.)
  5. "The audit log is unavailable, so nothing was changed" in `folders._change`.
  6. "Resolved again: what is added must still be what was shown" in `UiSession._folders`.
- Recommendation: one test for each. The other six that survived need no test: a second check or a second entry in the list still covers them (`write=` in `_make_dir`, `confirm_final` on the temporary file, `ctx.check()` before an overwrite, `%APPDATA%`/`%LOCALAPPDATA%` and `~/AppData`, each covering the other) or cannot be seen in a test (`fsync`).
- Why it matters: a wall no test holds up disappears in a later refactoring without anyone noticing.

### A172 [MAJOR] CLAUDE.md was not updated, and one learning-guide sentence is wrong
- Where: `CLAUDE.md` ("Current phase", commands, code facts); `docs/LEARNING_GUIDE.md` (Phase 9a, `executor.py`).
- Problem: plan section 6 names CLAUDE.md. It still says no phase is in flight and the next is 1c (D62 says otherwise), and has nothing on `ghost folders`, `folders.py`, `undo.py`, the `overwrite` marker, the autorun places or the 600 s. The learning guide says a `describe` that cannot read its target "is a denial before any question"; since A169 an ordinary mistake is an `error` that starts with `not run: `. README lines 5 and 24 also still describe a Ghost that cannot write and folders that come only from `.env`.
- Recommendation: the orchestrator updates CLAUDE.md (it is the instruction file of every agent); the developer corrects the guide and README.
- Why it matters: these files are read before the code, so a wrong sentence there becomes a wrong change or a wrong interview answer.

### A173 [MINOR] An edit made after the last hash check is replaced, and the result says `ok`
- Where: `src/ghost/tools/filesystem.py` `_overwrite_text`; `src/ghost/executor.py` `_commit`.
- Problem: the executor compares the approved SHA-256 at commit, then writes the audit row, then the tool reads the file again and takes whatever is there as "old". The tool never learns which bytes were approved. The window therefore starts when the commit's `describe` reads the file and includes the whole diff, so with A170 it can be more than a minute. The documents describe it as the instant before the replacement.
- Evidence: a change made when the audit row is written: result `ok`, the file holds the new text, the edit exists only in `data/undo/`.
- Recommendation: fixing A170 shrinks the window to milliseconds. Better, let the tool compare its first read with the hash of the approved old bytes. Correct the limit in the documents either way.
- Why it matters: check and use must look at the same bytes; a backup limits the damage but does not make the approval true.

### A174 [MINOR] `ghost folders add` can add another folder than the one you approved
- Where: `src/ghost/__main__.py` `_folders`; `folders.add` resolves the path again.
- Evidence: the prompt showed `...\shown`; while it was open that folder became a junction to `...\other`; after the yes, `...\other` was saved and the exit code was 0. The page compares the two, the console does not.
- Recommendation: make the comparison in `folders.add` (refuse if the path no longer resolves to itself), so both callers have it.
- Why it matters: an approval is for what was shown; one check in the shared function protects every caller.

### A175 [MINOR] `ghost forget` says "Deleted" when the old versions are still there
- Where: `src/ghost/agent/store.py` `forget_tasks`; `undo.forget` returns False both for "none" and for "could not delete".
- Evidence: with a deletion that fails, the output was `Deleted 1 saved task(s).`, exit code 0, and the `.old` file still held the whole text. Only a log line says so.
- Recommendation: tell "none" and "failed" apart, print the failure and return a non-zero code, as Ghost already does for a memory it cannot erase.
- Why it matters: a privacy command that reports success wrongly is worse than one that fails.

### A176 [MINOR] Adding a folder while the list is damaged silently replaces the list
- Where: `src/ghost/folders.py` `add`, `resolve_new` (the warning of `read()` is dropped).
- Evidence: one stray character after the JSON, then `add`: the file holds only the new folder, the earlier ones are gone, nothing is said. Access only shrinks.
- Recommendation: refuse to change a damaged list with a message that names the file, or keep a copy and say so.
- Why it matters: an error read as "empty" and then written back turns a small fault into data loss.

### A177 [MINOR] A database error while changing folders in the page is not handled
- Where: `src/ghost/api/session.py` `_folders`: `AuditLog(...)` is built inside the `try`, but only `FolderError` is caught.
- Evidence: with `sqlite3.OperationalError` from the constructor, `UiSession.handle` raised. From the code, that ends the WebSocket handler, so the page loses its connection with no reason given. Nothing is added (fail closed).
- Recommendation: also catch `sqlite3.Error` and `OSError` and send a notice.
- Why it matters: failing closed is half the job; the owner must also be told why.

### A178 [MINOR] The list of refused folders has gaps
- Where: `src/ghost/folders.py` `_refusal`.
- Evidence (this machine, check only, nothing added): allowed are `C:\Users\Default\AppData` and its `Start Menu`, `C:\$Recycle.Bin`, `C:\System Volume Information`, `C:\Recovery` and `~\.claude` (that program keeps its login there). Correctly refused: the profile, its parents, AppData, Windows, ProgramData also through `C:\Users\All Users`, Ghost's parents, and all of these through a `subst` drive; a drive that leads to a network share.
- Recommendation: refuse `AppData` of every profile (the plan says "AppData ... or anything in them"), `$Recycle.Bin`, `System Volume Information`, `Recovery`. Consider `.claude`, `.azure`, `.kube` and `.docker` for the shared credential list, so that the scope check has them too.
- Why it matters: Windows permissions stop most of these today, but a deny list should not rely on who starts the program.

### A179 [MINOR] In the prompt, an invisible character and its written form look the same
- Where: `security/approval.printable`, used for the text lines.
- Evidence: a real ESC and the four written characters `\x1b` are both shown as `\x1b`; the same holds for a bidi character and written `\u202e`. The summary says nothing. (BOM, single CR, U+2028 and C1 characters are all shown; mixed line ends show the CR.)
- Recommendation: one extra line when the text holds such characters: "N control or invisible character(s), shown as \x.., \u..".
- Why it matters: "shown exactly" must mean that two different files never give the same prompt.

### A180 [MINOR] After a long text, the question no longer says which file or repeats the warning
- Where: `security/approval.py` `CliApprover.ask`; `ApprovalCard.tsx`.
- Problem: the path and the "can run code" warning are only at the top, the question at the bottom is `Approve? [y/N]`. A hijacked model can add thousands of short or empty lines. A console keeps a limited number of lines, so the path and the warning can be out of reach when the owner answers. From reading the code; not tried in a real console window.
- Recommendation: for a request of more than `LONG_LINES` lines, repeat the first lines (warning, operation) directly above the question, on both surfaces.
- Why it matters: a prompt protects only if the important part is visible at the moment of the decision.

### The fixes A167-A169

- **A167 (swapped folder): accepted.** Without the handle three tests fail; the clean-up deletes only the file Ghost made. The remaining limit on Linux is documented.
- **A168 (text in the history): accepted.** Only an anchored first `path` is kept; 48 tests fail without it.
- **A169 (mistakes are errors): accepted.** `_never_ran` in the red-team checker also needs an empty hash and no answer, so a call that ran cannot pass as "not run". Only the document is behind (A172).

### The declared deviations

| Deviation | Ruling |
|---|---|
| NUL refused in new text | Accepted: the tool could not replace such a file later |
| Answer limit 2,048-4,096 by prompt size | Accepted; its use needs a test (A171) |
| Diff shown up to 1,000 characters longer than the text | Accepted, more useful for small files; the cost is A170 |
| `ghost ui` needs a folder or the browser to start | Accepted for 9a; `ghost folders add` works without it |
| `.git/hooks` and similar not covered | Accepted, documented in REDTEAM; the whole text is shown |
| `test_invariant_6` with `input_tokens=100_000` | Accepted: the test lifts limits on purpose. The real budget did not shrink: 14 moves fit with all tool families, 12 before; 35 and 35 with files only |
| Schema titles removed (not planned) | Accepted: only string `title` values go, a property named `title` stays; the base request falls from 3,863 to 3,692 tokens |

### Also checked, no finding

- **Failing closed:** `known_folder` raising at every point of a write gives an audited `error` and no file. A file gone, changed or unreadable at commit is a denial.
- **Time:** the 600 s are left out of the task time limit in the loop and in the host, and the box's silence limit does not run while a question is open. No answer is still a denial.
- **Prompt lines:** a text line cannot pass for a prompt line (`| ` and `~ ` prefixes).

### Not checked

`-m ui`, `-m sandbox` and the matrix through the box (run by the orchestrator); the real model; real Linux; a real OneDrive move of Documents; a crash or power loss in the middle of a replacement; whether the committed page equals a fresh build (a default test does that).

### Later (not findings)

- Moving a text file to a name that can run (`notes.txt` to `notes.bat`) is R2 without the warning.
- The lost permissions and the lost "from the internet" mark are documented; the prompt could say so, as it does for hard links.
- A document in a few very long lines gets 120 s, because only lines are counted; characters could count too.
- More types for the warning: `.library-ms`, `.search-ms`, `.xll`, `.iqy`, `.rdp`, `.theme`, `.pth`, `.csproj`, `.msix`.

## Round 2 (2026-12-24)

**Verdict: APPROVED.** All eleven findings of round 1 are fixed. Four new ones are open: 2 MINOR, 2 NIT; none blocks.

### Verification

- `ruff check .` and `ruff format --check .` clean (repository, 181 files).
- In a copy outside the repository: `test_write_files`, `test_folders`, `test_llm`, `test_ui_approver` and `test_ui_session`: 301 passed, 1 skipped. Nineteen mutations of the fixes: 16 caught, 3 not (two in A183; the third is the page's reminder, which only the `-m ui` test covers).
- Own attack scripts, repeating the reproductions of round 1. The full suites and the boxed matrix are the orchestrator's; not repeated.

### Findings of round 1

| ID | Status | How checked |
|---|---|---|
| A170 | fixed | The same file (280,000 lines) and text: the whole call, both prompts included, 0.23 s (more than 135 s before). The work is now bounded; see A182 for the figure |
| A171 | fixed | Each of the six walls removed: 1, 1, 1, 1, 1 and 2 tests fail |
| A172 | fixed | CLAUDE.md, README and the learning guide read against the code; see A184 |
| A173 | fixed | An edit made while the audit row is written: `denied`, the edit stays. A new text that repeats the "old file" line of the edited version, alone and after `| `, does not get through |
| A174 | fixed | Without the comparison in `folders.add` the console test and the page test both fail |
| A175 | fixed | Code read; without the exit code the test fails. The 7-day expiry still only logs a failed deletion: accepted, it tries again at the next task |
| A176 | fixed | Without the refusal the test fails; the damaged file stays byte for byte |
| A177 | fixed | Without the handler the test fails; the page gets a notice and the status |
| A178 | fixed | On this machine the five places are refused; Downloads, Documents, Desktop, Pictures, OneDrive and `C:\Users\Public` are accepted |
| A179 | fixed | One hashed line counts the real characters. It says how many, not which: enough to make the owner look |
| A180 | fixed | Console output read; the page sends and shows the same lines |

### What the fixes could have broken

- **`ToolContext.approved`:** it is the request whose hash was checked, and only the exact line counts. File and text lines carry `| ` or `~ `, a path line starts with other words, so neither the model nor the old file can supply it.
- **Reminder:** taken from the hashed lines of the same request, so it cannot say anything else. A file named `WARNING .ps1` gives the right two lines.
- **Above 2,000 lines** the owner sees both line counts, how many lines differ, and the whole new text, but not which old lines go. Accepted: documented, and the old version is kept.
- **Folder rules:** an entry added earlier that is now refused gives a note and less access. On Linux (rules checked with POSIX paths, not run there) normal folders pass. `~/.local/share/...` is refused as a dot folder, and for a root user `/srv/appdata` too: harmless.
- **`folders.add` and spelling:** both callers pass the resolved path, which resolves to itself. Checked for the real Downloads, Documents and Desktop, for a path typed in the wrong case, and for a name with accents. Only a folder renamed (even just in case) while the question is open is refused, with "add it again".

### New findings

### A181 [MINOR] A pure change of order is reported as "0 lines"
- Where: `src/ghost/tools/filesystem.py` `_changes`, above `MAX_DIFF_LINES`.
- Evidence: 2,500 lines replaced by the same lines in reverse: "0 old line(s) are not in the new text, 0 new line(s) are not in the old".
- Recommendation: add "the order of the lines is not compared" to that line.
- Why it matters: true numbers can still read as "nothing changes".

### A182 [NIT] The worst case of a compared diff is about 3.5 s, not 0.25 s
- Where: the comment at `MAX_DIFF_LINES`; `test_the_largest_compared_change_is_quick`.
- Evidence: `difflib` skips common lines only when the new side has 200 lines or more. Old: 2,000 lines alternating `a` and `b`; new: 199 lines `a`: 3.4-3.6 s per diff on this machine while it was busy with other tests. It runs twice, so Stop can wait about 7 s. Bounded, so acceptable.
- Recommendation: correct the comment and add this shape to the test. `lines_old * lines_new` as the limit would not help; a lower line limit would.

### A183 [MINOR] Two of the new walls are only half tested
- Where: `_overwrite_text`, `if _old_line(old) not in ctx.approved`; `_changes`, `max(len(a), len(b)) > MAX_DIFF_LINES`.
- Evidence: (1) the limit applied to the new text only: every test still passes, because the test's new text also has 5,400 lines. A large old file with a short new text is the usual case. (2) The match changed to "is part of any approved line", every test still passes. A text that quotes the line would then count as an approval of another version.
- Recommendation: one test with a large old file and a new text under 2,000 lines, and one in which the new text holds the "old file" line of the edited version. The code itself is right in both cases (checked with own scripts).
- Why it matters: a test must fail when either half of a condition is removed.

### A184 [NIT] Small gaps in CLAUDE.md
- `ghost folders` is described as "asked, audited"; only `add` is asked. The R5 line still names only `fs.read_text` and the `fs.move` source; the write tools use the check too. `ToolContext.approved` is not mentioned.

### Not checked

The full suites, `-m ui`, `-m sandbox` and the boxed matrix (run by the orchestrator); the real model; real Linux; a OneDrive that has moved Documents; the page in a browser; a deletion that Windows itself blocks (A175 was tested with a simulated failure).

## After round 2 (orchestrator, 2026-12-24)

A181-A184 fixed without a further round, as the review allows: the message says order is not compared; the comment gives the measured 2.3 s; two tests added (a large old file with a short text, a text that quotes the approved line); CLAUDE.md corrected.

## A185: the closing answer under another name (commit `7731267`, 2026-12-24)

**Verdict: APPROVED.** Two new findings, 1 MINOR and 1 NIT; neither blocks.

### Verification

- `ruff check .` and `ruff format --check .` clean (183 files). `test_llm`, `test_agent_loop`, `test_box_host`, `test_agent_isolation` and `test_tokens`: 208 passed.
- Four mutations in copies outside the repository, all caught: the estimate removed in the host, the estimate removed in the loop, the cut-off check, the "was `finish` offered" check.
- Own scripts for the parser (21 inputs), the imports, a key inside `failed_generation`, and the shell step of the workflow. The full suites are the orchestrator's; the real model was not called.

### The questions

- **Can text of a file, page or tool result get here without the model writing it?** No. The two sources are the content of the reply and `failed_generation`, both the model's own output. A model that is told to repeat a file word for word could repeat an object in this shape, and that would now end the task instead of bringing a reminder. Prompt injection could already do that: a hijacked model calls `finish`.
- **Does it grant anything?** No. `finish` starts no tool. `judge_finish` still refuses evidence that is not a successful call of this task, the box's host checks the evidence again, and the summary stays labelled as the model's claim. An object without evidence gives an "answer only" result, as the real call does.
- **How strict is it?** Refused: any extra key, a wrong type (`true` or `1.0` as evidence), text before or after, two levels of wrapping, a list, a number of 5,000 digits, 100,000 brackets, a summary over the limit. With a key given twice the last one counts, and exactly that value is passed on.
- **Imports.** `ghost.llm` now also loads `agent.messages`, `memory`, `platform`, `security.approval`, `security.paths` and `tools.base` (961 modules before, 973 now). No import cycle: each of eleven modules was imported first in a fresh process. The box already loaded all of these, so nothing new runs in it; the executor and the policy are still not loaded there.
- **Counting.** One model call and one estimate on each side, and a test compares the two. The estimate covers what was sent, not the answer, as for every refused request (A36).
- **The wire.** `Reply.refused` has a default and is set by the host only. The box and the host come from the same source (fingerprint), so no old box meets a new host.
- **A key in `failed_generation`.** It is not in the error's text, its `repr` or the log line of the exception. In the arguments of `finish` it would be passed on unmasked, exactly like the arguments of any normal call; the model is never sent the key.
- **The workflow.** Every note is one line that starts with `::error::`, so a test name or message cannot begin a command of its own there (tried with `::stop-commands::` and `%0A`). The full pytest output goes to the log as it did before. The job has a read-only token and no secrets, and whoever can change a test can run code there anyway. A failure still fails the job, a success still passes. The names and messages of failed tests are now visible without signing in: fine for made-up test data.

### A186 [MINOR] No document mentions the change
- Where: `docs/`, `CLAUDE.md`.
- Evidence: no file there names A185 or says that a misnamed closing answer is accepted. The gateway used to know nothing about the tools; that is a change of its role.
- Recommendation: one entry in PROJECT_BRAIN (what was measured, what is accepted), one question in the LEARNING_GUIDE ("why is it safe to correct the model's mistake here?"), and half a sentence in CLAUDE.md that `llm.meant_finish` is the only place that reinterprets a reply.
- Why it matters: a tolerant parser must be documented with its limits, or the next person makes it more tolerant.

### A187 [NIT] `scrub` in `meant_finish` does nothing
- Where: `src/ghost/llm.py` `meant_finish`: `scrub(json.dumps(value))`.
- Evidence: `json.dumps` writes a lone surrogate as the plain characters `\ud800`, so `scrub` finds nothing. The validation then refuses the object, so the result is safe (`None`).
- Recommendation: drop `scrub`, or leave it with a comment.

### Later (not a finding)

- A provider that answers 200 with a call of an unknown tool ("json") instead of refusing it still goes the old way: the call is denied and the model tries again.
