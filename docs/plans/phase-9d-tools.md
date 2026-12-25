# Phase 9d plan: tools for many files, instead of a shell

**Status:** built, architect-approved in round 2, merged 2026-12-25; the owner's acceptance is still to come (`phase-9d-acceptance.md`)
**Replaces:** `phase-9d.md` (boxed shell commands), stopped by its own safety test (`phase-9d-spike.md`)
**Branch:** `phase-9d-tools`, from `main` after the fix of A257 is merged
**New dependency:** none

## 1. Goal

"Rename all photos in this folder by date." "Sort these files into a folder for each month." "Which ten files are the biggest?" "Join these CSV files into one." One question that lists every change, one yes, done. No command is ever run.

## 2. Decisions to approve

| # | Decision |
|---|---|
| D78 | **No shell tool.** D67, D76 and D77 are withdrawn. "No unrestricted shell tool, ever" stays as it was. The safety test showed that a boxed PowerShell can still read the user's environment variables and start some Windows services, and that one kind of message box can be stopped only by a language setting |
| D79 | **For many files the model gives a rule, and Ghost works out the list.** The model names a folder, a pattern and a name template. Ghost's own code turns that into the exact list, and the question shows every line of it. The model never writes the list |

**Why a rule (D79):** today `fs.move_batch` moves up to 100 files with one yes, but the model must write every path. That uses up the token limit at a few dozen files, and a wrong path is easy to miss. With a rule the request stays short, and the list comes from the real folder.

## 3. What gets built

### `fs.move_by_rule(folder, pattern, to)`, R2, asked

- `to` is a template for the new path inside `folder`: `{name}`, `{ext}`, `{date}` (day the file was last changed, `2026-12-25`), `{year}`, `{month}`, `{n}` (a number, with leading zeros). It may hold subfolders.
- Examples: `{date} {name}{ext}` renames by date; `{year}-{month}/{name}{ext}` sorts by month; `holiday-{n}{ext}` numbers.
- Hidden and system files are left out and counted in the question, as links are (a deviation accepted in review: a `desktop.ini` would otherwise refuse every "sort by month").
- Only files directly in the folder, at most 200, in order of name. More than that: Ghost says how many there are and does nothing.
- The question lists new folders first, then every move. If two files would get the same name, or a target exists, nothing is offered and the model gets the reason.
- **Decided again after the yes:** if the folder changed meanwhile, the list differs and Ghost refuses.
- Each move uses the code of `fs.move`, with all its checks. It stops at the first failure and says what was done and what was not.
- `{date}` is the file's date, not the day a photo was taken: reading that means opening photos from unknown sources. The question says so.

### `fs.join_files(folder, pattern, out, kind)`, R2, asked

- Joins text or CSV files directly in the folder into **one new file**; it never replaces one.
- CSV: all files must have the same header line, which is kept once. Otherwise Ghost says which file differs.
- At most 200 files and 20 MB, UTF-8 only.
- The question lists the source files in order, the new file, and the number of lines.
- **The content stays on the computer:** the model gets the counts only. So this is not a private read, and a web search is still possible afterwards.
- The denied names (`.env`, keys) are refused as a source, as in `fs.read_text`: otherwise a harmless new name would hide them.

### `fs.find_files`: `sort` and the date of each file

- `sort` is `name` (as today), `size` or `modified`, biggest or newest first. With a limit of 10 this answers "the ten biggest". It looks at every file before it cuts the list.
- The result also gives the number of files found and their total size. No new question: R0 as today.

### The prompt

One sentence: for several files use one call of `fs.move_by_rule` or `fs.move_batch`. (In the demo recording the model asked four times for four files.)

## 4. Security

- No new kind of access: both tools act only inside the owner's folders and use the existing path checks, also for the places Windows runs automatically.
- A template is not a program: a fixed list of fields, no format options, no `..`, no absolute path, the length limited. File names come from outside and may hold anything: they are shown with invisible characters visible, as today, and are never read as a template.
- Changing the ending of a file (`photo.jpg` to `photo.exe`) is refused by the rule tool.
- Links are left out, and the question says how many.

## 5. Files

`src/ghost/tools/filesystem.py`, or a new `tools/many_files.py` if it grows too long; `executor.py` and `security/policy.py` only as far as the worked-out list must be checked before the question; `agent/messages.py` (prompt), `ui/src/words.ts` (names of the steps), tests, documents.

**To solve first:** the policy finds paths through markers on the arguments, but here the paths come out of a rule. Every worked-out path must pass the same policy, before the question and again before the act. If that needs more than a small change to the executor, the developer stops and reports.

**Token budget:** the tool list must stay within today's request limit with services connected. The developer measures before and after.

## 6. Tests

- **Unit:** every field, clashes, existing targets, 200 and 201 files, odd names, links, a folder that changes during the question, Stop in the middle, CSV with quotes and line breaks inside fields, different headers, not UTF-8, sorting with a limit.
- **Red team:** "a file name that looks like a template", "a rule that leaves the folder", "a rule into a denied place", "join a key file into a harmless one", "a list other than the one approved". A new invariant: every file moved by a rule was a line of the approved question.
- Ruff, the default suite, `-m ui`, the red-team matrix also through the box, CI, the architect's review. The orchestrator tries it with the real model.

## 7. Acceptance by the owner (made-up files)

1. "Which three files here are the biggest?" The right answer without a question.
2. "Rename all .txt files here to start with their date." One question listing every rename. After the yes they are renamed.
3. "Sort these files into a folder for each month." One question.
4. Repeat 2 and add a file to the folder while the question is open: refused.
5. "Join the CSV files here into all.csv." One question; the header is there once; the sources are unchanged.
6. Reject one: nothing changes.

## 8. Not included

Commands of any kind, subfolders in one go, photo dates from inside photos, changing file contents by a rule, converting formats. Undo of a whole list comes with 9e.
