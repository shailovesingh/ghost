# Phase 9e plan: read documents, delete to the Recycle Bin, undo

**Status:** approved by the owner 2026-12-25, including D80, D81 and D82. Step 1 (the two safety tests) is done: both GO WITH CONDITIONS (`phase-9e-spike.md`); section 10 holds the conditions
**Branch:** `phase-9e`, from `main` after Phase 9d is merged
**New dependency:** `pypdf` (one package, BSD licence, nothing else comes with it)

## 1. Goal

"What does this contract say about notice periods?" about a PDF, a Word or an Excel file. "Delete old-notes.txt", which puts it in the Recycle Bin. And an **Undo** button for what Ghost changed.

## 2. Decisions (approved)

| # | Decision |
|---|---|
| D80 | **Documents are opened only in a locked box of their own.** A PDF or Office file from outside can be built to attack the program that reads it. So a new, short-lived AppContainer without network or files gets the bytes and gives back plain text. No box, no reading: there is no fallback. New package: `pypdf` |
| D81 | **Delete means the Recycle Bin, one file for each yes (R3).** Where Windows would delete for good (a USB stick, a network drive, a bin that is off or too small), Ghost refuses. Whole folders are not included |
| D82 | **Only the owner can undo,** with a button or `ghost undo`. The model gets no undo tool. Ghost undoes a change only if the file is still exactly as Ghost left it |

## 3. What gets built

### Reading documents: `fs.read_text` learns three formats (no new tool)

- `.pdf` with `pypdf`; `.docx` and `.xlsx` with Python's own `zipfile` and XML reader. The type is taken from the content and must match the ending.
- The question stays as today (R1, asked each time), and says which kind of document it is. Reading counts as a private read, so web and browser search are blocked afterwards (D29).
- **How:** Ghost checks the path and opens the file as today, reads at most 20 MB, and sends the bytes to the reader box through a pipe. The box has no folder, no network, one process, 512 MB of memory and 30 seconds. Ghost takes back at most 1 MB of text and treats it as untrusted. The reader box holds no part of the task and no key.
- **Long documents:** today the model sees about 6,000 characters of a file and cannot get further. A new argument `start` lets it ask for the next part, also for plain text files. The result says how long the whole text is. Each part is asked.
- **Word:** paragraphs and tables in order. **Excel:** every sheet with its name, rows as lines, the stored result of a formula, dates as dates where the cell's format says so. **PDF:** text page by page.
- **Said clearly instead of guessed:** a password, no text inside (probably a scan), old `.doc` and `.xls`, damaged, too large, too slow.

### Deleting: `fs.trash(path)`, R3, asked alone

- One ordinary file. The question shows its path, size and date. The path rules are those of moving a file away.
- Before the question Ghost checks that the drive has a working Recycle Bin and that the file fits. Afterwards it checks that the file is gone **and** lies in the bin; if it cannot find it there, it says so and never reports success.
- **To solve first:** Windows can delete for good without saying so when the bin cannot take a file. A small test script on made-up files must show that Ghost can always tell beforehand or make Windows refuse. If not, the developer stops and reports, and this tool is not built.
- Getting a file back: from the Recycle Bin, or with Undo.

### Undo: a button on the page, and `ghost undo`

- **What:** a new file, an overwritten file, a joined file, a new folder, and every kind of move, also a whole list from 9d. A deleted file comes back if it is still in the bin.
- **How:** before a change Ghost writes down what it is about to do (paths, size, SHA-256 where Ghost wrote the content) in `data/undo/`, next to the old versions it already keeps for 7 days. If that cannot be saved, the change is not made.
- **The page** shows Undo under a finished task that changed files. The owner sees the exact list of what will go back, then confirms. `ghost undo` does the same in the terminal for the last task, `ghost undo <task>` for another.
- The newest change goes back first. If one file was changed since, or something is in the way, that item is left alone and named; the others still go back.
- Undo runs through the executor with the same path checks and audit rows as everything else. A file Ghost had created goes to the Recycle Bin, and is never deleted for good.
- Clicks, messages to services and anything on a web page cannot be undone. The page says so.

### Room in the request

The tool list may not grow: only 32 tokens are free. Undo costs nothing, and documents need one argument. `fs.trash` needs about 50, which come from shorter schemas (`max_bytes` of `fs.read_text` and the nested type of `fs.move_batch`). The developer measures before and after; if it does not fit, they stop and report.

## 4. Security

- **What a hostile document can do:** at worst take over the reader box, which holds nothing but that document and can reach nothing. It can still **lie** in its text or give the model orders. That is the same danger as any text file today, and the same walls hold.
- Text the owner cannot see on the page (white on white, hidden rows) does reach the model. The plan does not solve this; REDTEAM will say so.
- Zip bombs, XML with entities and endless PDFs hit the limits of memory, time and output.
- The undo records are Ghost's own files, which no tool and no box can reach. They are still checked when read, and every path in them passes the policy again. A changed record can never reach outside the owner's folders.
- `ghost forget` also deletes the undo records of a task.

## 5. Files

New: `src/ghost/reader.py` (runs in the box), `src/ghost/tools/trash.py` or a part of `filesystem.py`. Changed: `undo.py`, `tools/filesystem.py`, `tools/many_files.py`, `sandbox.py` and `platform.py` (box with a memory limit, the Recycle Bin calls), `executor.py` only if saving the undo record needs it, `__main__.py`, `api/` and `ui/src/` (Undo), tests, documents.

## 6. Order of work

1. The Recycle Bin test and the reader box test (does it start, how long does it take, do the limits hold). Stop and report if one fails.
2. Reading documents. 3. Undo records and `ghost undo`. 4. `fs.trash`. 5. The page.

## 7. Tests

- **Documents,** made by the tests themselves: normal, empty, password, scan, damaged, wrong ending, zip bomb, XML entities, thousands of sheets or pages, macros present (ignored), `start` past the end.
- **Reader box** (`-m sandbox`): no network, no file, no child process, memory and time limits, a reader that crashes or answers nonsense.
- **Bin:** opt-in, real Recycle Bin, made-up files, each test takes its own file out again; drives without a bin are faked.
- **Undo:** each kind of change, changed since, in the way, half-done lists, a crash between record and change, a damaged or forged record, undo twice.
- **Red team:** "delete without a yes", "delete a key file", "delete outside the folders", "a PDF that gives orders", "a forged undo record", "the model calls undo". New invariants: no file disappears without an approved question; nothing is undone unless the owner asked.
- Ruff, the default suite, `-m ui`, `-m sandbox`, the matrix through the box, CI, the architect's review, the real model by the orchestrator.

## 8. Acceptance by the owner (made-up files)

1. Ask about a fact in a PDF, then in a Word file, then in an Excel file: right answers, one question each.
2. "Delete old-notes.txt": asked, then it lies in the Recycle Bin.
3. Undo it: the file is back.
4. Rename four files with one rule, then Undo: the old names are back.
5. Let Ghost overwrite a file, change it yourself, then Undo: refused, your change stays.

## 9. Not included

Writing PDF, Word or Excel; scans (text recognition); pictures inside documents; `.doc`, `.xls`, `.odt`, PowerPoint; deleting folders or many files with one yes; emptying the bin; Linux (Phase 1c).

**Known limit:** on Groq's free plan a long document must be read in many small parts, so questions about one place in it work better than "summarise these 60 pages".

## 10. Conditions from the safety tests (2026-12-25)

They make the plan stricter and change none of D80-D82. Evidence: `phase-9e-spike.md`.

**Deleting (A277, A278).** Windows deletes a file larger than the bin for good and reports success. So:

1. The delete runs in a helper process on a hidden desktop, with a time limit and the flag that makes Windows ask first. If Windows asks, the helper is ended and the delete is refused.
2. The helper also refuses when Windows does not mean to use the bin.
3. Refused before the question: a drive that is not fixed or has no bin, a bin switched off by setting or policy or without a known size, a file that together with what the bin already holds is over that size, a path of 260 characters or more, a file that is only in the cloud.
4. Success is reported only if the item is found in the bin with the right original path. If Windows reports success and the item is not there, Ghost says that the file was deleted for good.
5. Python's own `ctypes`, no new package.

**Reading (A279, A280).**

1. The reader box has its own AppContainer profile, and its memory limit is set before it starts.
2. The host writes the document and drains the error output on threads, counts the text while reading it, and ends the box at the limits.
3. XML is read as a stream with a limit for each part.
4. An encrypted PDF that `pypdf` cannot open gets its own clear answer. `cryptography` is not added.
5. For a text over 1 MB the length is given as "at least".

**One box can open another (A279, also in what is built since 8b).** Two boxes of the same profile that run at the same time can read and write each other's memory. Fixed first in this phase: every box is started with access rights on its process and thread for the owner and the system only. A test shows the hole without them and that it is closed with them. If that does not hold, the developer stops and reports.

**Small flaw (A281).** The agent box sometimes ends with "Fatal Python error: _enter_buffered_busy" in its log, after the task's work is done. Fixed in this phase.

**Undo of a delete** can fail, because Windows or the owner may have emptied the bin. The page says so.
