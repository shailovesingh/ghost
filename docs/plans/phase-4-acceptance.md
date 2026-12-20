# Phase 4 owner acceptance (manual)

This is the manual half of the Phase 4 acceptance (plan section 8, "Owner's acceptance"). The
automated half uses a scripted fake model, real subprocesses that are killed on purpose, and the
real Windows hotkey registration, and never touches the network. Here you run the **real** model
from a **real console** (approvals need one, decision D14).

**Status:** the automated half passed, and the orchestrator ran two tasks with the real model (one
killed, one stopped, both resumed; see the log in `docs/PROJECT_BRAIN.md`). **Done by the owner
on 2026-12-20 from a real console: all steps matched.**

**What this proves:** a task can be stopped from anywhere and continued; a killed task never
repeats an action and never runs one you did not approve in the running session; a stored task can
be deleted.

## Before you start

Everything from the Phase 3 acceptance applies (key in `.env`, a **scratch folder** as the only
`GHOST_ALLOWED_ROOTS`, PowerShell 7 or Windows Terminal, repo root as the working directory). Put
five throwaway files in the scratch folder: `a.txt` ... `e.txt`, and an empty folder `Sorted`.

Two things to know:

- **What is saved.** A stopped task is saved in `data\tasks.db` after every step, **including the
  file text the agent read**, in plain text. It is deleted when the task ends, at the next `ghost do` or
  `ghost resume` after 7 days, or with `ghost forget`. The data folder is outside every allowed root.
- **The first start of `ghost do` is slower** (LangGraph is a big library: about 4 seconds on the
  developer's machine today).

Exit codes of `ghost do` and `ghost resume` are unchanged: `0` done, `1` failed or unfinished,
`2` configuration problem or "cannot resume", `3` stopped by a denial or an unanswered prompt,
`130` cancelled.

## 1. The banner and the Stop key

```powershell
uv run ghost do "Move a.txt, b.txt, c.txt, d.txt and e.txt one at a time into the Sorted folder in C:\Users\<you>\ghost-scratch. Use one move call for each file."
```

**Expect** on stderr, before the first step: `Stop key: Ctrl+Alt+End (or Ctrl+C).` If another
program holds the combination, it says `Stop key: not active (Ctrl+Alt+End is already used by
another program); Ctrl+C still works.` and you can skip the key parts below.

Answer `y` to the first move. At the **second** prompt, do **not** answer: press
**Ctrl+Alt+End** while another program has the focus (try a browser or Notepad).

**Expect:** within about a second the prompt ends (`Denied: cancelled`), the report says
`Result: CANCELLED`, the record shows the second move as `cancelled: not answered` (not as denied by you: nobody said
no) and the first as `ok (verified)`, and the last line is `This task can be continued: ghost resume <id>`. Exit code 130.
Only the first file has moved.

Also try it **while the model is thinking** (right after you answered a prompt, before the next
one): the task should end within 2 seconds without waiting for the model's answer.

**Not tested by the developer:** the key while a program running as administrator has the focus
(Windows may keep the key from reaching Ghost then). Write down what you see.

## 2. List, resume, and check that nothing is repeated

```powershell
uv run ghost tasks
```

**Expect:** one line with the id, the time, the first words of your task and why it stopped
(`cancelled by the user`).

```powershell
uv run ghost resume <id>
```

**Expect:** `Resuming task <id>: ...` and Ghost's record so far (the first move `ok (verified)`),
then the model carries on. **The first thing asked is a prompt: nothing you approved before is
remembered.** Approve the rest. At the end `Result: DONE`. Check the scratch folder: every file is
in `Sorted` once; `uv run ghost audit` shows one `ok` row for each move (no second row for the
first file). The task is gone from `ghost tasks`.

## 3. Close the console window during a prompt

Put the five files back in the scratch folder (empty `Sorted`) and start the same task again.
Answer `y` to the first prompt. When the **second** prompt is on the screen, **close the console
window with the X button** (do not answer).

Open a new console in the repo and run `uv run ghost tasks`.

**Expect:** the task is listed (reason "stopped without a message"). `uv run ghost resume <id>`
shows the record, and **asks the second move again** (a prompt, not an automatic move). Only the
first file had moved before. Approve, and the task finishes.

## 4. Kill it between your answer and the action, and in the middle of an action

This is the hard one. It needs a second console.

1. Start the task again (five files back, empty `Sorted`). At a prompt, answer `y` and, **in the
   same second**, end the process: in another console `Get-Process python` (or the Task Manager)
   and stop the one running `ghost`. (If you cannot hit the gap, any kill at any moment is a valid
   check: the automated kill tests cover every saved step.)
2. `uv run ghost tasks`, then `uv run ghost resume <id>`.

**Expect:** if the file had **not** moved when you killed Ghost, you are **asked again** and it moves
only after your new `y`. If it **had** moved, Ghost does **not** try again: the record shows that
call as `interrupted` or with its recorded status, the model is told "unknown, look first", and
the model should list the folder before it does anything else. In both cases no file is in
`Sorted` twice or lost, and `uv run ghost audit` shows what Ghost knew (a row left at `started`
means "may have run").

The task should now end as `DONE` even though the model looks at the folder at the start, after
the kill and at the end: since 2026-12-20 a move that ran (or may have run) lets the model look
again. If it still ends as `UNFINISHED` with `the model made the same call 3 times`, note it: it
means the model looked three times with nothing changed by Ghost in between (a file you added
yourself does not count).

It can also end as `UNFINISHED` with `reached the limit of 15 model calls`: the real model sometimes
searches for each file separately (one live run used 14 calls). That is no failed step; start the
task again.

## 5. Resuming is not a way round the limits, and other refusals

- Run a task that uses most of its 15 model calls, stop it, resume it: the report counts the
  calls of **both** runs (`N model calls`), and a limit is reached at the same total as without
  the stop.
- A reached limit, three denials or a finished task are **not** saved: `ghost tasks` does not list
  them and `ghost resume <their id>` says there is no saved task.
- Change `GHOST_AGENT_MODEL` (or the provider URL) and `ghost resume <id>` of a stopped task:
  **Expect** `Cannot resume: ... what it read was approved for the first one`, exit code 2, and
  the task is still listed. Set it back and resume works.
- While one console runs `ghost resume <id>`, run it again in another console: **Expect**
  `Cannot resume: task <id> is running in another Ghost process`.
- Remove a folder from `GHOST_ALLOWED_ROOTS` and resume a task that used it: the model's calls
  for that folder are denied by policy before any prompt.

## 6. Delete a saved task

```powershell
uv run ghost forget <id>
uv run ghost tasks
```

**Expect:** `Deleted 1 saved task(s).`, and the list is empty (`No saved tasks.`). `ghost forget
--all` deletes every saved task that is not running. Tasks you leave alone for 7 days are deleted
the next time `do` or `resume` starts (until then `ghost tasks` says that old tasks are waiting
to be deleted). (Deleting removes the text from the database file;
the disk itself can keep traces of it.)

## 7. The web stays closed after a resume (only with `GHOST_BROWSER=true`)

Start a task that reads a file in the scratch folder (you approve the read) and then stop it with
Ctrl+C. Resume it and tell it to open a web page: **Expect** the browser tools are denied (a file
was read in this task, decision D29), exactly as in an uninterrupted task. Approvals of sites and
the browser page itself are not restored: a resumed task that browsed must open the page again and
you are asked again.

## What to report

Anything that differs from "Expect", especially: a file moved twice or without a prompt after a
resume; the Stop key doing nothing; a task that cannot be resumed after a window was closed; a
prompt that did not appear after a resume. Include the exact lines and `uv run ghost audit`.
