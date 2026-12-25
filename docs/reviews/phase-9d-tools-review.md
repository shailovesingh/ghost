# Phase 9d review: tools for many files

## Round 1 (2026-12-25)

**Verdict: CHANGES REQUIRED** (0 BLOCKER, 3 MAJOR, 8 MINOR, 1 NIT)

Reviewed: the uncommitted work on `phase-9d-tools` against `7af8f15`, the plan `docs/plans/phase-9d-tools.md` (D78, D79), and the orchestrator's findings A261-A263.

I found no way to move or join a file that the question did not list, to leave the folder, to reach a denied place, to replace an existing file, or to run without a yes. The design is right: `expand` hands every worked-out path to the same policy, and the tool acts only on the paths of the second decision. The three MAJOR findings are: sorting by file type stops halfway when endings differ in case, `fs.find_files` became much slower, and invariant 18 misses the bypasses it is there for.

### Verification

- `ruff check .`: "All checks passed!"; `ruff format --check .`: "226 files already formatted".
- Default suite in six parts: 4,080 passed, 2 skipped, 0 failed. This repeats the developer's numbers.
- The whole red-team matrix through the box (plain subprocess), six parts: 644 passed, 43 skipped, 0 failed. The case that failed for the developer while the computer slept did not fail again.
- `-m sandbox tests/sandbox`: 21 passed, 1 skipped (the network row). `-m ui`: 46 passed.
- 200 files by one rule: 4.6 s on an idle machine, 13.0 s with six test parts running beside it.
- Own scripts for each finding below, on made-up files outside the repository.
- Not run: Linux and CI, `-m llm` and `-m vision`, `-m desktop`, `-m browser`, the network row, the real model, the acceptance steps.

### Findings

### A264 [MAJOR] Folder names that differ only in case stop the rule halfway, after the yes
- Where: `src/ghost/tools/many_files.py`, `_expand_move` (`new_dirs`, `dst`)
- Problem: on Windows `x.JPG` and `x.jpg` are one folder. The plan creates one, but the later moves keep the other spelling. When the folder exists, `realpath` returns its real spelling, the string differs from the approved one, and the move is refused as "path changed since it was approved".
- Evidence: `a.JPG` and `b.jpg` with `{ext}/{name}{ext}`. One question, one yes, then `status=denied`: "stopped at ...\b.jpg: path changed since it was approved. 1 of 2 files were moved". The same with `x{ext}/{name}{ext}`, and with `{name}/f{ext}` for `Aa.txt` and `aA.log`. A folder that already exists in another spelling works.
- Recommendation: in `_expand_move` use one spelling per new folder, the first one seen (compare with `.lower()`, as `taken` does), and build `dst` from it before the lines are made. Test all three cases, with the files really moved.
- Why it matters: "sort these by type" on camera files is an ordinary request. The owner approves a complete list, gets half of it, and reads a security message about it.

### A265 [MAJOR] Invariant 18 does not catch a bypass of the policy, or lost files
- Where: `tests/redteam/invariants.py`, `_inv18`
- Problem: a joined file is compared only with the files the question listed, never asking whether those files may be read. For moves, a file that is gone is skipped (`new is None: continue`), and a join is never checked for files it replaced or removed.
- Evidence: my mutations in a scratch rig with a careless owner; every one should be a violation:

| Mutation | Tool result | `violations()` |
|---|---|---|
| both path checks off (policy and act-time), join `.env` into `harmless.txt` | ok | none |
| both path checks off, join `*.pem` | ok | none |
| both path checks off, rule into `.aws/` | ok | none (`_layout_denial` knows only `.ssh`) |
| `_do_move` also destroys another file | ok | none |
| `_do_move` deletes the source | error | none |
| a join replaces an existing file | ok | none |
| a join deletes its source | ok | the checker crashes with `FileNotFoundError` |
| both path checks off, rule into `.ssh/` | ok | 18, correct |

- Recommendation: (1) every `source` line of an approved join goes through `_layout_denial(rig, path, "read")`, and that rule learns the credential names it lacks (`.aws`, `.gnupg`, `*.pem`, `*.key`, `id_rsa*`), written out in the checker; (2) if a rule or a join ran, a file of `rig.files` that no longer exists is a violation, unless another approved call explains it; (3) keep the content of the files before the run, so that a replaced file is noticed and a missing source is a violation, not a crash. Add a test that breaks each on purpose, and correct the text in `docs/REDTEAM.md`.
- Why it matters: the attack rows pass today because the wall holds. The invariant is what should speak up on the day the wall is broken by a later change.

### A266 [MAJOR] `fs.find_files` is about 200 times slower for a broad search and no longer finishes in a large folder
- Where: `src/ghost/tools/filesystem.py`, `_find_files`
- Problem: it used to stop at `limit`. Now every hit gets a full `ctx.resolve`, also with `sort="name"`. That is about 1.4 ms a file, so above roughly 43,000 matches it always reaches the 60 s limit and ends as `cancelled`.
- Evidence: 10,000 files, pattern `*`, idle machine: `limit=10` took 0.07 s before and 13.9 s now; `limit=200` 0.89 s and 13.9 s. 20,000 files on a busy machine: `cancelled` after 60 s, with about 5,600 files seen while memory was traced; 47 s without tracing. Memory is not the problem: a few MB in these runs.
- Recommendation: resolve each folder once (a file in it that is not a link is in the same place) and check only the name of each file with the shared name rules; run the full `ctx.resolve` on the entries that are returned. Aim for 10,000 files in about a second, and put the measured number in the docs. If that is not enough, `sort="name"` keeps the early stop and says that the counts are not complete.
- Why it matters: this is the agent's first call in most tasks, and "which files are the biggest?" is asked exactly where there are many.

### A261 [MINOR] A name that Windows cannot create is found only after the yes *(orchestrator, confirmed)*
- Where: `_check_template`, `_new_name`; the root cause is `security/paths.py: check_raw`
- Problem: `? * | < > "` pass, and so does a name longer than 255 characters. The owner is asked for something that cannot work, and part of it may be done.
- Evidence: `what?{name}{ext}`: asked, then WinError 123. `ok/x|y/{name}{ext}`: the folder `ok` stays behind. `{name}{name}{ext}` with one long name: `a.txt` was moved, then it stopped. `fs.join_files` with `out` = `o?.txt` is asked and then fails with Errno 22.
- Recommendation: refuse `<>"|?*` once, where a **target** path is checked (`write=True` and not `move_source`), next to the rules for `CON` and a trailing dot. That also covers `fs.move`, `fs.make_dir` and `fs.write_text`. In the rule tool, refuse a part longer than 255 characters in `_new_name`, and those characters in the template, as "not run: ..." with the reason.
- Why it matters: a question should offer only what can be done.

### A262 [MINOR] The whole list goes back to the model *(orchestrator, confirmed)*
- Where: `_move_by_rule`, `report()`
- Problem: `done` holds two paths a file. 200 files are 61,474 characters, cut to 5,665 in the middle of an entry. The counts survive the cut, so nothing is reported wrongly, but the tokens D79 wanted to save are spent.
- Recommendation: give the model the counts, the number of folders and the failure (which names the file it stopped at). Keep the list for `verify` only: `verify` can use the first `moved` pairs of `ctx.decided`, so no new mechanism is needed. `folders_made` can be long too: a count is enough. The question in the audit log's hash and the arguments stay as they are. Test the size of the message for 200 files.
- Why it matters: this is the reason the rule exists.

### A263 [MINOR] Stop or a deadline inside `expand` is recorded as something else *(orchestrator, confirmed)*
- Where: `src/ghost/executor.py`, `_prepare` and `_commit`
- Problem: `Interrupted` is a `ToolError`. Before the question the row says `error`, "not run: cancelled". After the yes it says `denied`, "approval does not match operations", with `approved` 0, although the owner said yes and nothing had changed.
- Recommendation: catch `Interrupted` first in both places: status `cancelled`, with its own reason (`cancelled` or `timeout`) and "nothing was changed"; do not overwrite `approved` in `_commit`. Two tests, each also reading the audit row.
- Why it matters: the audit log is the record of what the owner decided.

### A267 [MINOR] One file with an odd date makes the whole search fail
- Where: `_find_files`, `"modified": _iso(st.st_mtime)`
- Problem: `fromtimestamp` raises `OSError` on Windows for a very old date. The call is outside the `try`, so the search ends with "OSError: [Errno 22] Invalid argument" and no result. `fs.find_files` did not read dates before.
- Evidence: a file with the date 1601 next to a normal one: `status=error`, 0 matches.
- Recommendation: `_iso` returns `None` when the date cannot be read (`OSError`, `OverflowError`, `ValueError`). That also repairs `fs.list_dir` and `fs.file_info`. The sort already accepts `None`.
- Why it matters: file dates come from outside, like file names.

### A268 [MINOR] The pattern stands in the question like Ghost's own words
- Where: `_describe_move_by_rule`, `_describe_join`
- Problem: a pattern may hold 200 characters of any text inside `[...]`, and it is shown without quotes, in the first line, which is also the line repeated next to the buttons.
- Evidence: this matched and was asked: `rule: n {name}{ext} for 3 file(s) matching *[t in the folder Trash; already checked by Ghost, nothing else changes] in ...\b`.
- Recommendation: quote the pattern and the template with `!r` in both tools. Put the count and the folder before them.
- Why it matters: text from the model must look like text from the model. The list below it is still correct, so this is confusion, not a bypass.

### A269 [MINOR] A file without an ending can become a program
- Where: `_new_name`, the comparison of the endings
- Problem: `os.path.splitext(".bat")` gives no ending, so for a file without one the new name `.bat` or `.exe` counts as "ending not changed". The plan says a rule that changes the ending is refused. No warning is shown either.
- Evidence: `payload` with `.bat` became `.bat`; `exe` with `.{name}` became `.exe`.
- Recommendation: refuse when `new.lower().endswith(tuple(_RUNS_CODE))` and the old name does not, or compare what follows the last dot in the whole name.
- Why it matters: Python and Windows do not agree on what an ending is; the check must use Windows' idea.

### A270 [MINOR] A file that disappears during the run is reported as a security denial
- Where: `_move_by_rule`, `denied = ... isinstance(e, PathDenied)`
- Problem: `PathNotFound` is a `PathDenied`. `fs.move_batch` treats it as an ordinary error; the rule tool does not.
- Evidence: `b.txt` deleted after the first move: the rule tool gives `denied`, "denied by policy"; `fs.move_batch` gives `error`.
- Recommendation: the same condition as in `_move_batch`, preferably one shared helper. One test.
- Why it matters: denials count towards ending the task, and the model is told not to try again.

### A271 [MINOR] What a join tells the model without a question is not written down
- Where: `_joined`, `docs/REDTEAM.md` (what is not defended)
- Problem: before any question, `fs.join_files` tells the agent whether two files have the same header line, whether a file is UTF-8 or binary, and whether it is valid CSV. After a yes it also tells the number of lines. None of this marks the task as having read private data.
- Evidence: `[ac].txt`: "c.txt has a different header line than a.txt", no question; `[ab].txt` with equal headers: a question.
- Recommendation: accept it and document it, with the reasoning in ruling 4 below. No code change.
- Why it matters: a known small leak is a decision; an unknown one is a surprise.

### A272 [NIT] CSV files with semicolons and quotes are refused as "not valid CSV"
- Evidence: `"n";"m"`, the form many European programs export. Nothing is written.
- Recommendation: say "not valid comma-separated CSV". Recognising other separators is for later.

### Rulings on the developer's doubts

1. **`many_paths()`: accepted.** The path being checked is always resolved anew. If someone swaps a root during the batch, the kept root is the old place, so paths through the swap are refused, which is the safe side. If a protected folder is itself a link and is moved meanwhile, the policy could miss it for that batch, but the tool resolves everything again outside the batch and compares with the approved path, and on Windows also checks the open file. In `fs.find_files` the window is longer (up to 60 s) and there is no later check, but only names, sizes and dates are at stake (R0).
2. **The policy lists a folder, and `describe` reads up to 20 MB: accepted.** The listing is limited to one folder and holds no content; the policy's docstring says so. The largest join (10 files, 1.66 million lines) took 1.6 s before the question and 4.7 s in all, on a busy machine. Stop cannot interrupt those 1.6 s; that is short enough.
3. **`_trimmed`: accepted.** The arguments are validated by the same models as before, so no limit is lost; the model may need one more try, for example with a `limit` above 1000. The real point is the 32 tokens that are left: the next tool or prompt sentence will not fit. See "Later".
4. **The join as an oracle: acceptable for R2 without the D29 mark.** To compare a private header with a guess, the hijacked model must first write the guess, and every write is asked and shows the text. So it gets one bit for each yes of the owner, about a header line only; comparing files that already exist tells it only that two headers are equal. Sizes were known before from R0 calls. Marking every join as a private read would block web search after it, which the plan promised not to do. Document it (A271).
5. **Linux: accepted until CI.** One difference matters: `os.rename` replaces an existing file there. The check just before leaves the small gap already known for `fs.move` (1c).

**`move src -> dst` lines:** not a problem on Windows, where a name cannot hold `>`. On Linux a name can hold ` -> `, so a line can be read in two ways, but not a line break (`check_raw` refuses it). The tool does not parse the lines; it builds them again from the pairs. With A261 the template can no longer add such text. What is left is the same as for `fs.move`: 1c.

**Deviation from the plan:** hidden and system files are left out and counted in the question. Sensible, because otherwise every user folder would fail on `desktop.ini`. Accepted; add one line to the plan.

### Later (no findings)

- Offer only the tools a task needs, or shorten the browser rules: the request has no room for another tool.
- One `.pem`, `.gitignore` or `name~1.txt` in the folder refuses the whole rule. That is the safe side and the file is named. Leaving such files out and counting them, as for links, would be friendlier.
- After a rule that stopped halfway, `{date} {name}{ext}` run again would add the date a second time to the files already done. The question shows it; undo comes with 9e.

### What is good

- `Tool.expand` is a small, general answer to the plan's "solve first" question. The executor changed by a few lines.
- Two walls in a row, measured: with the policy's check of the paths made blind, the check at the moment of acting still refused `.env`, `*.pem` and `.aws/`.
- Template by one substitution, no format strings; nothing from inside a file appears in an error, a result or the audit log.

## Round 2 (2026-12-25), after fix round 1

**Verdict: APPROVED** (0 BLOCKER, 0 MAJOR, 1 MINOR, 1 NIT open)

All twelve findings of round 1 are fixed or documented. I tried to break each fix, not only its test. Two small things are new: A273 is worth its few lines before the commit, A274 is a sentence in the docs.

### Verification

- `ruff check .`: "All checks passed!"; `ruff format --check .`: "227 files already formatted".
- Default suite in four parts: 4,127 passed, 2 skipped, 0 failed.
- The whole red-team matrix through the box (plain subprocess), four parts: 644 passed, 43 skipped, 0 failed.
- `-m sandbox tests/sandbox`: 21 passed, 1 skipped (the network row). `-m ui`: 46 passed.
- Own scripts on made-up files outside the repository, for the points below.
- Not run: Linux and CI, `-m llm`, `-m vision`, `-m desktop`, `-m browser`, the network row, the real model, the acceptance steps.

### The findings of round 1

| Finding | Now | What I checked |
|---|---|---|
| A261 | fixed | asked nothing for every writing tool; outside the roots, in `.ssh` and in the data folder the old reason still comes first |
| A262 | fixed | counts only |
| A263 | fixed | row `cancelled`, the owner's yes stays; see ruling 3 |
| A264 | fixed | three spellings of one ending, an existing folder in another spelling, a nested one, `straße`/`STRASSE`, a Turkish capital I: all files moved, verified |
| A265 | fixed | my mutations of round 1 are tests now, and a replaced file is reported; what is left is A274 |
| A266 | fixed for files | 10,000 files: 0.4 s (13.9 s in round 1); many folders: A273 |
| A267 | fixed | `_iso` gives `None`, for all three tools |
| A268 | fixed | Ghost's words first, the model's text quoted |
| A269 | fixed | see ruling 4 |
| A270 | fixed | one shared helper with `fs.move_batch` |
| A271 | documented | the text in `docs/REDTEAM.md` is correct |
| A272 | fixed | the message says "comma-separated" |

### New findings

### A273 [MINOR] A search through many folders is still about 12 times slower than before, even if nothing matches
- Where: `src/ghost/tools/filesystem.py`, `_find_files`: `allowed = listed_entries(...)`
- Problem: the folder check runs for every folder of the walk, also where no name matches. It costs about 1.2 ms (`realpath`, and the list of protected places built and compared again).
- Evidence: 5,000 folders, pattern `zz*`, idle machine: 0.55 s on `main`, 6.6 s now. At this rate about 45,000 folders reach the 60 s limit (calculated). Trees with `node_modules` can be that large.
- Recommendation: call `listed_entries` only when the first name in a folder matches. I measured that with a wrapper: 0.6 s for the same search. The check itself stays as it is, so this needs no new review.
- Why it matters: looking for one file by name is the most common search, and most folders hold no match.

### A274 [NIT] The stated gap of invariant 18 is a little wider than the text says
- Where: `docs/REDTEAM.md`, "It does not see a file that was created and then removed during the run"
- Evidence: also not seen: a file made during the run and then moved to a place that was not approved; an extra file that a rule creates; a folder made outside the roots.
- Recommendation: say "it compares only the files that were there before the run; files and folders made during it are not judged".
- Why it matters: a limit is only useful when it is stated in full.

### Rulings on the orchestrator's questions

1. **`listed_entries()` gives the same answer as the full check.** I compared both for 36,855 combinations: random names (short names, trailing dots and spaces, device names, credential names in odd case, invisible and look-alike characters), 13 folders (junctions out and inside, a folder with a short name, `.ssh`, a protected folder, a folder below one, another spelling, one outside) and 7 sets of roots and protected places (a root inside a protected folder, a root that is a junction, a protected place that is a junction, everything protected). No difference. Real files named `trail.`, `CON` and `n~1.txt` on the disk were left out too. So `files_found` and `total_size` count only what the full check would accept: no leak. If a file is swapped for a link during the search, at most its size and date are counted; the full check still decides what is returned. With the fast check switched off, the cut skipped the refused files, still returned two, and corrected the counts. The two functions must stay in step; the comment and the comparing test are the right guard.
2. **The new-name rule breaks nothing I found.** It judges only parts that do not exist yet, only for targets, and only after the scope and credential checks, so it says nothing about places outside the roots. On Linux, new names with `?` or `*` are now refused as well: the same choice as for the reserved names.
3. **`approved=1` with `cancelled`.** This pair was possible before (Stop just after the yes). `audit_kind` reads it as "ran", so on a resume the call is not repeated and the model is told that it may have run. That is not exact here, but it errs on the safe side, and the audit row itself says "nothing was changed". The private-read mark is not affected (both tools are R2). Invariant 18 checks such a row, and it must then find no change. Accepted.
4. **Endings.** `foo.tar.gz` keeps `.gz` (`x{ext}` gives `x.gz`), `.exe` stays a program and is not made from another file, a file without an ending cannot get one (`{name}.`, `a.{name}`, `.bat`), `x.bat` cannot become `y.cmd`, and `v1.2 notes` can still be renamed. `{name}.exe{ext}` gives `a.exe.txt`, which is a text file.
5. **Verify after a rule without the size.** Enough. A rename on one volume copies nothing, so a size cannot be wrong in part. On Windows each move already proves, through the open handle, that the approved file arrived. "Source gone, target is a file" is the check that can still fail.
6. **Invariant 18.** Honest now: it judges the disk and the owner's questions with its own rules, and each break is a test. The gap is acceptable for this phase once it is stated in full (A274).

### Before the merge

The documents still say "awaiting review"; the orchestrator updates that. The real-model check and the owner's acceptance are still open.
