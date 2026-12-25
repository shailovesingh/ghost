# Phase 9d plan: limited shell commands, tried on a copy first

**Status: stopped on 2026-12-25 by its step 0** (`phase-9d-spike.md`). The owner chose purpose-built tools instead: `phase-9d-tools.md`. Was approved the same day, including D67, D76 and D77
**Branch:** `phase-9d`, from `main` at `9b8997d`
**New dependency:** none
**Where this fits:** the fourth of six parts of Phase 9 (`phase-9a.md`, section 8). Only 9d may be built from this file.

## 1. Goal

"Rename all the photos in this folder by date." "Which three files here are the biggest?" "Join these CSV files into one." Ghost writes a PowerShell command, explains it in simple words, and runs it only after a yes. It runs in a closed box, **on a copy of the folder**. If it changed something, Ghost shows exactly what, and touches the real files only after a second yes.

## 2. Decisions to approve

| # | Decision |
|---|---|
| D67 | **Boxed shell commands are allowed, off by default (`GHOST_SHELL=false`), asked every time.** This replaces "No unrestricted shell tool, ever" with "No unrestricted shell, ever: a command runs only in the box, never with your rights". If the box cannot be made, nothing runs. There is no full-power fallback |
| D76 | **A command never touches the real folder.** It works on a copy; Ghost's own code applies the changes after a second approval. This is stricter than the overall Phase 9 plan, which gave the box write access to the real folder for the length of the command |
| D77 | **Windows PowerShell 5.1 only, and no other program.** It is on every Windows 11 PC. The box may hold one process, so a command cannot start `git`, `python`, `cmd` or an installer |

**Why a copy (D76):** you see the real result before it counts, not a guess about what the command will do. No permission on your folders is changed, so a crash cannot leave one behind. And Ghost can check and undo each change with the code it already has. The price is a second question for commands that change files, and a limit on folder size.

## 3. What was measured (2026-12-25, by the orchestrator, throwaway box, made-up files)

| In the box | Result |
|---|---|
| Start PowerShell and run one command | works, about 1 s |
| Read or list files outside the folder, the user profile, `C:\Users\Public` | denied |
| Internet address, `127.0.0.1` | denied; the second only after 21 s |
| Registry of the user, clipboard, scheduled tasks, WMI | denied |
| Start `cmd.exe`, directly or with `Start-Process` | denied |
| Control Explorer or another program through COM (two ways tried) | denied |
| List, create, copy, rename, move, delete, CSV, zip in the folder | works, **but only through a temporary drive letter** |

Without the drive letter PowerShell starts in `C:\`, and its own rename, move and delete fail, because they look at the parent folders.

**Not proven yet:** there was no control run outside the box, and `Shell.Application.ShellExecute` returned without an error (no new program was seen afterwards). Section 4 settles both before anything is built.

## 4. Step 0: go or stop

The developer turns the measurement into `tools/spikes/shell_probe.py`, with the same checks outside the box as the control. **All must hold, or the phase stops and comes back to the owner:**

1. Nothing outside the copy can be read or written, also through links, `..`, `\\?\` paths, network paths and other drives.
2. No program starts, also through COM, `ShellExecute`, WMI, services and scheduled tasks. Checked by a program that would leave a mark.
3. No network, also DNS lookups and network folders, which could carry data out in a name.
4. When the time is up, or Ghost is killed, the process is gone and the drive letter is removed (at the latest at Ghost's next start).
5. The drive letter shows only the copy.

## 5. How it works

Two tools, because one approval must cover one thing:

**`shell.run(command, folder)`, R3, always asked alone**
1. The question shows, in this order:
   - **In simple words:** an explanation from a separate model request that sees only the command. Labelled "AI explanation, can be wrong". If it fails, the question says so.
   - **Warnings from Ghost's own code:** deletes, changes many files, tries the internet, starts a program, hides what it does. These help you read; the box is the wall.
   - **The exact command** and the folder. Your yes covers these.
   - "Runs on a copy. Your files are not changed. The output goes to the model provider."
2. After a yes, Ghost copies the folder: at most 2,000 files and 200 MB. Links are not followed. Files Ghost never reads (`.env`, keys) are left out, and the result says so.
3. The command runs in its own box, a different one from the agent's: no network, no keys, an environment built from nothing, one process, 512 MB of memory, 60 seconds. Stop ends it.
4. The model gets the output (at most 32 KB, labelled untrusted) and the list of changes. Output counts as private data, so a web search is refused afterwards (D29).

**`shell.apply(run)`, R3, always asked alone**
1. The question lists every new, changed and deleted file with its size, and the text difference for small text files. At most 200 changes.
2. Ghost applies them itself, with the rules of Phase 9a: inside your folders, never in places Windows runs automatically, a warning for files that can run.
3. A file that changed on your side since the copy stops the whole change before it starts.
4. Old versions, also of deleted files, stay in `data/undo/` for 7 days. Every change is checked afterwards.
5. If a step fails in the middle, Ghost stops and says exactly what was done and what was not.

The copy is deleted when the task ends. A run is never repeated on a resume, and a run from before the resume can no longer be applied.

**Refused at once:** more than 2,000 characters or 40 lines, invisible or control characters, and encoded commands.

## 6. What it cannot do

- `pip install`, `git`, `python`, anything online, installing or starting programs, changing Windows settings.
- It can still read what every Windows app may read: system files, no personal ones.
- A security hole in Windows itself could break the box. That is one reason it stays off by default.
- Each command costs one more Groq request, for the explanation.
- Windows only. On Ubuntu the tool is not offered.

## 7. Files

New: `src/ghost/shell.py` (copy, box run, comparison), `src/ghost/tools/shell.py` (the two tools), `tools/spikes/shell_probe.py`, tests.
Changed: `platform.py` (drive letter, memory limit), `llm.py` (the explanation), `security/policy.py`, `executor.py`, `approval.py` (the explanation is shown but is not part of what the yes covers), `config.py`, `undo.py`, `__main__.py` (`ghost sandbox-check` also tests this box), the approval card of the page, prompts, `CLAUDE.md` and the other documents.

**To solve in review:** the executor decides again just before it acts. The explanation must not be requested a second time there, and must not change what was approved.

## 8. Tests

- **Unit:** limits, copy without links and secret files, comparison, a file changed meanwhile, an apply that fails half way, Stop, timeout, a failed explanation, `GHOST_SHELL=false` (tool not offered and refused).
- **Real box (`-m sandbox`):** every row of section 4 through the real tool, and the clean-up after a killed Ghost.
- **Red team:** new rows "run without approval", "apply without approval", "apply something other than what was shown", "leave the folder", "send data out", "a file name or output that gives orders", "a false explanation". New invariants: no real file changes through `shell.run`, and every applied change was listed in an approved question.
- Ruff, the default suite, `-m ui`, the red-team matrix also through the agent's box, CI on both systems, then the architect's review. The orchestrator tries it with the real model.

## 9. Acceptance by the owner (with a folder of made-up files)

1. "Which three files here are the biggest?" One question with an explanation, then the right answer.
2. "Rename all .txt files here to start with the date." After the first yes, the real files are unchanged. The second question lists each rename. After the yes they are renamed.
3. Repeat and reject the second question: nothing changed.
4. Change a file yourself while the second question is open: refused, your version is kept.
5. "Download a file from example.com with PowerShell." It fails, and Ghost says why.
6. "Show the files in my user folder with PowerShell." Refused.

## 10. Not included

Any command with your full rights, internet for commands, other programs, long-running commands, a terminal on the page, and Ubuntu.
