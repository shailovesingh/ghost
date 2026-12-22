# Phase 6 owner acceptance (manual)

> **Status: done.** The owner ran it on 2026-12-22: all steps matched.

The automated part runs `ghost ui` with a fake model. It covers:
- `uv run pytest -q`, `-m ui` (Playwright's own Chromium, plus real console Ctrl+C and Ctrl+Break);
- the orchestrator's attack run (25 attacks, all refused).

Here you check the real thing: **your own browser**, **the real model** and **made-up files**. The approval buttons must count exactly like `y` and `n` in the console.

**What this proves:**
- You can start a task, watch its steps, approve and deny each prompt, press Stop, and read the report, all from the page.
- Every step is still audited.
- The page can't be reached by another address name or without the launch key.
- Ctrl+C in the console ends `ghost ui` cleanly.

## Before you start

1. **A test folder** inside one of your `GHOST_ALLOWED_ROOTS`, for example `<root>\ui-test`, with three files of **made-up** content: `a.txt`, `b.txt`, `c.txt` (one line each, anything). Use `<root>\ui-test` below for its full path.
2. Your `.env` as for `ghost do` (key and allowed roots). Vision and the browser can stay off.
3. Use PowerShell 7 or Windows Terminal from the repo root. Keep that window visible; it is the server's console.

## Steps

1. **Start it.** Run `uv run ghost ui`.
   **Expect:**
   - Your default browser opens a tab at `http://127.0.0.1:<port>/`.
   - The `#t=...` part disappears from the address bar after a moment.
   - The page shows Ghost's status: model, folders, idle.
   - The console prints the same address with `#t=...`. Keep it: a reload or a second tab needs it.

2. **Approve one step, deny another.** In the task box, type:

   `In <root>\ui-test, create a folder named sorted and move a.txt and b.txt into it`

   Press **Start**.
   **Expect:**
   - Step lines appear as the model works.
   - An approval card shows the tool, the risk and the exact lines, such as `make folder ...\sorted`, with a countdown. The buttons work only after a moment.
   - Click **Approve** for the folder.
   - When the card for the move(s) appears, click **Deny**.
   - The task ends with a report. Ghost's record shows the folder as made and the move as denied, beside the model's own summary.
   - The folder `sorted` exists, and `a.txt` and `b.txt` are still where they were.

3. **Stop during a prompt.** Start this task:

   `In <root>\ui-test, move c.txt into the folder sorted`

   When its approval card appears, press **Stop** instead of answering.
   **Expect:**
   - The card closes.
   - The report says the task was **cancelled** (stopped) and can be continued with `ghost resume <id>`.
   - `c.txt` has not moved.

   Then, in a second console, run `uv run ghost forget <id>` (or `ghost resume <id>`, if you'd like to finish it in the console).

4. **No answer means no.** Start the step 3 task again and don't touch the card.
   **Expect:**
   - After the countdown (120 s) the card closes as timed out.
   - The task ends as stopped (nobody answered).
   - Nothing moved.

   You may skip this step if you're short of time; a test covers it.

5. **The audit has everything.** In the second console, run `uv run ghost audit --limit 10`.
   **Expect:** rows for the listing, the folder (ok), the denied move, and the cancelled or timed-out ones. The same as for `ghost do`.

6. **The walls, from your own browser.**
   - a. Open `http://localhost:<port>/` (same port, but `localhost` instead of `127.0.0.1`). **Expect:** a plain *Misdirected request*, not the page.
   - b. Open `http://127.0.0.1:<port>/` **without** the `#t=...` part. **Expect:** the page loads but says *"No launch token in the address. Open the address that `ghost ui` printed."* No status, and no Start that works.
   - c. Open the full printed address in a **second tab**. **Expect:** the new tab works, and the first tab says *"Another page took over this Ghost session."* and stops working.

7. **Ctrl+C ends it cleanly.** In the server's console, press **Ctrl+C**.
   **Expect:**
   - `ghost ui` ends within a few seconds.
   - **No** `Traceback` and **no** `KeyboardInterrupt` text.
   - The page says it lost the connection.

## Afterwards

- Delete the `ui-test` folder.
- Tell the orchestrator "all steps matched", or say which step differed and what you saw.
