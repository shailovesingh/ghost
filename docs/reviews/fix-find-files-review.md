# Fix review: `fs.find_files` without a folder (A306)

## Round 1 (2026-12-26)

**Verdict: CHANGES REQUIRED** (0 BLOCKER, 1 MAJOR, 2 MINOR, 3 NIT)

Reviewed: the uncommitted work on `fix-find-files` against `d748c98`, without `docs/plans/phase-9f.md`. The planned prompt sentence is judged below but is not in this code yet.

The security side is sound: I found no new way to a place outside the allowed folders or to a protected one. The MAJOR finding is about the answer: with more than about 28 hits, the model sees only the first folder's.

### Verification

- `ruff check .`: "All checks passed!"; `ruff format --check .`: "247 files already formatted".
- Default suite without `tests/redteam`: 3367 passed, 3 skipped. `tests/redteam`: 1098 passed. Both repeat the developer's numbers.
- Own probe scripts on made-up folders in the temp directory (deleted afterwards), named in the findings and answers.
- Reported by the orchestrator, not repeated by me: in 3 of 4 real-model tasks without a folder the model still searched folder by folder; with the extra sentence, both tasks that ran used one search.
- Not run: the boxed rows (`-m sandbox`), the real model, Linux and CI, `ghost ui`.

### Findings

### A307 [MAJOR] With many hits the model sees only the first folder's
- Where: `src/ghost/tools/filesystem.py`, `_find_files` (`result`); `agent/messages.py`, `observation_content` (6,000 characters)
- Problem: sorted by name (the default), hits come folder by folder, and the result is cut to 6,000 characters for the model. Later folders disappear. The result says it was cut and gives the total, but not that a whole folder is missing or which one. The tool description ("give one only if the user names it") and the planned "once" steer the model away from asking again per folder.
- Evidence: 60 PDFs in the first folder and `wanted.pdf` in the second: 28 of the 60 are shown, `wanted.pdf` is not; the counts say 61. Before the fix, one call per folder showed the first hits of each.
- Recommendation: when `root` is left out, return `root` as folder -> files found there (`{"C:\\...\\Downloads": 60, "C:\\...\\Documents": 1}`) instead of a list. It is the first field, so it survives the cut and tells the model where to look. Count after the refused hits are removed; with nested folders a hit belongs to the folder it was walked under. In the description, replace "give one only if the user names it" with "give one if the user names it or to narrow a cut result" (or shorter). Test it through `observation_content`, not only on the raw data.
- Why it matters: a tool result is only what fits in the model's request; a correct answer that is cut in the wrong place is a wrong answer.

### A308 [MINOR] A folder listed twice in `GHOST_ALLOWED_ROOTS` is searched and counted twice
- Where: `filesystem.py`, `_allowed_folders`; the settings and `folders.effective` do not remove doubles among the `.env` folders
- Evidence: roots `(C, C)`, and `(C, C in capitals)`: the one file appears twice, `files_found` is 2. The same happens if two entries reach one folder, because settings resolve links first.
- Recommendation: skip a folder whose `normcase` is already in the list, in `_allowed_folders`; one test.
- Why it matters: counts and total size are reported to the owner as facts.

### A309 [MINOR] The learning guide still shows the old tool
- Where: `docs/LEARNING_GUIDE.md`, section 2.2 (schema with `"required": ["root", "pattern"]`) and the `fs.find_files` row in Part 3
- Recommendation: one half-sentence in the Part 3 row (no `root`: all allowed folders in one call, and why), and `"required": ["pattern"]` in the example.
- Why it matters: the owner repeats this document in interviews.

### A310 [NIT] An optional `FsPath` is accepted for every mode; only `read` needs it
- Where: `src/ghost/tools/base.py`, `unmarked_path_fields`
- Problem: every path that is given is still seen by the policy (see the answers). What the policy cannot see is what a tool does when the path is left out. For a read that is a scope the tool must check itself, as here; for a write or move it would be a target nobody was shown, unless `describe` says it.
- Recommendation: accept the optional form for mode `read` only, until a tool needs more (the optional fields in `undo_tool.py` are a plan, not registered arguments; confirm with the suite). Add one test that an optional read is accepted and seen by `iter_path_args`, and that `FsPath.read | FsPath.write_new | None` is refused.
- Why it matters: a guard should open only as far as the case that needed it.

### A311 [NIT] "Find files by name" no longer says that folders are found too
- Where: the description of `fs.find_files`
- Recommendation: "Find files and folders by name (...)", if the A195 room allows.

### A312 [NIT] The `searchall` row runs with one allowed folder
- Where: `tests/redteam/test_matrix.py`. The several-folder case is covered by unit tests only, which is enough. Optionally say so in the "Existing test" column of `docs/REDTEAM.md`, which now says only "the matrix".

### The questions asked

- **Reach.** All orders of three nested folders, one holding `.ssh`, `data` and a junction to the outside: each file once, nothing protected, nothing outside. An allowed folder that is itself protected, gone, a file, or became a junction before the call is skipped and named.
- **A folder swapped during the search.** An ordinary folder: `listed_entries` and the last full check hold (A266). An *allowed folder itself* replaced by a junction after the check at the start: names from the junction's target are returned (probe: `R2\out.txt`). This is not new: with a given `root`, or any other file tool, it works even when swapped before the call, because `resolve_in_roots` resolves the allowed folder again at each check. The new code is stricter. No tool of the agent makes links or moves an allowed folder, so it takes another program with the owner's rights. **Later item:** compare the allowed folders with where they were at task start, once, in `resolve_in_roots`.
- **The registration check.** 16 shapes tried. Accepted: only `str` or `str | None` with a marker, and for each the policy sees the given value. Refused: two markers in one union, `| int`, `| list[str]`, lists, dicts, tuples, `Path`, an optional model. An empty `root` is refused by the path check, `null` means left out. See A310 for the one thing to tighten.
- **Policy and audit.** The policy need not know the folders: it and the tool use the same fixed `ctx.roots`, and names are R0 (sent without asking) in each of them already. The audit row without `root` is acceptable: it means "all allowed folders", its reason already reads "R0 within allowed roots", and adding or removing a folder is audited. Only the `.env` folders of that day cannot be read back. I would add nothing; if wanted, one list of folders per task is the place, not one per search.
- **Red-team row or invariant.** The row is enough for one R0 tool with an implied scope. It can fail: with the walk moved to the parent folder *and* both name checks switched off, all 17 cases fail; with only the walk moved, they pass because the checks still hold, which is the wall working. If a second tool gets an implied scope, make it an invariant (every returned path lies in the rig's root).
- **Stop, limit, sort, counts.** Correct over several folders, apart from A307 and A308. The time limit covers the whole search and returns what was found so far.
- **A195.** Holds. Measured room in the tightest case (longest addresses, every service connected): the system prompt can grow by at least 115 characters, and fails at 130.
- **Over-engineering.** No. `skipped_folders` and the pruning of nested folders both earn their place.

### The planned sentence in `system_prompt`

"If the user names no folder, call fs__find_files once without root." in the rule "Do not guess. Look first ...": the **place is right** (it is the rule that makes the model look) and it **fits** (68 characters with its space). It is guidance, not a wall, so it changes nothing in security. Two remarks on the wording:

1. "Names no folder" is also true of "write a poem", so it can cause a needless search. Better: "If the user names a file but no folder, call fs__find_files once without root." (79 characters with its space, still fits). It differs from the wording that was tried, so try it with the real model when the limit allows; two tasks are little evidence for either.
2. "Once" makes A307 matter more. Fix A307 in the same change.

Pin the sentence with a small prompt test, and run the A195 test again: together with any longer description, no more than about 115 characters may be added. State in PROJECT_BRAIN what was and was not tried with the real model.

## Round 2 (2026-12-26)

**Verdict: APPROVED** (0 BLOCKER, 0 MAJOR, 0 MINOR, 2 NIT new)

### Verification

- `ruff check .`: "All checks passed!"; `ruff format --check .`: "248 files already formatted".
- Default suite without `tests/redteam`: 3372 passed, 3 skipped. `tests/redteam`: 1098 passed. Both repeat the developer's numbers.
- Own probe (deleted afterwards): 2,112 searches over six folders, nested or with similar names, in every order and number, partly with one listed twice in other capitals. In each, the counts per folder add up to `files_found` and no path is returned twice.
- Reported by the orchestrator, not repeated by me: with the final sentence, three real-model tasks that name a file but no folder each used exactly one search without `root`, all answers right; "three biggest files" used two calls without `root`.
- Not run: the boxed rows (the orchestrator runs them), the real model, Linux and CI, `ghost ui`.

### The findings of round 1

| Finding | Ruling |
|---|---|
| A307 [MAJOR] later folders cut away | **Fixed.** `root` is folder -> files found, the first field. With 21 folders of long names all 21 are still visible at 6,000 characters; when a full request forces the result down to 2,000 or 1,000, 14 and 6 are. The description now allows a `root` to narrow a cut result. The test goes through `observation_content` |
| A308 [MINOR] folder listed twice | **Fixed**, also in other capitals |
| A309 [MINOR] learning guide | **Fixed** |
| A310 [NIT] optional path for every mode | **Fixed**: `read` only, tested both ways |
| A311 [NIT] "and folders" | **Fixed** |
| A312 [NIT] note on the red-team row | **Fixed** |

Counting a hit for the deepest searched folder above it is right: that is the folder it was walked under. Leaving folders out of the count matches `files_found`. The prompt sentence is in the right rule, with the reviewed wording, and pinned by a test.

### New

### A313 [NIT] Almost no room is left in the largest request
- Where: the A195 test in `tests/test_web_search.py`, the case with the longest addresses
- Evidence: it still passes with 20 more characters in the system prompt and fails with 30 (round 1: 115).
- Recommendation: nothing to change here. Phase 9f must make room before it adds a tool, a description or a prompt rule; say so in its plan.
- Why it matters: the limit holds today, but the next sentence added anywhere will break it.

### A314 [NIT] PROJECT_BRAIN is behind the real-model run
- Where: the A306 log entry ("a sentence ... much like the one now there led to one search in two tasks")
- Recommendation: at commit, write the result with the final sentence: three tasks, one search each; "three biggest files" took two calls.

The Later item of round 1 (compare the allowed folders with where they were at task start) stays open for a later phase.
