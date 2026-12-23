# Phase 7 owner acceptance (manual)

> **Status: done.** The owner ran it on 2026-12-23: all steps matched.

The automated part already passed:
- the default suite, `-m desktop`, `-m ui` and `-m browser`;
- the orchestrator's attack script (13 of 13);
- `-m llm` with the real model, which includes the two-session memory test.

Here you check the real thing yourself: **the real model**, **your own console** and **made-up files**.

**What this proves:**
- A preference is stored only after your `y` to its exact text.
- A new process follows the preference.
- A secret-looking text is refused.
- A preference never gives permission for anything.
- Forgetting empties the store.
- `GHOST_MEMORY=false` turns everything off.

## Before you start

1. **A test folder** inside one of your `GHOST_ALLOWED_ROOTS`, for example `<root>\memory-test`. Put three files of **made-up** content in it: `invoice.pdf`, `report.pdf` and `notes.txt`, one line of text each (they don't need to be real PDFs). Use `<root>\memory-test` below for its full path.
2. Your `.env` as for `ghost do`, with the key and the allowed roots. Vision and the browser can stay off.
3. Use PowerShell 7 or Windows Terminal from the repo root.

## Steps

1. **Memory is on.** Run `uv run ghost info`.
   **Expect:** a line `Memory:    on (GHOST_MEMORY; a preference is stored only after your y)`.
   Then run `uv run ghost memory`.
   **Expect:** `No preferences. Add one with: ghost memory add "<text>"`. If you see older entries, write them down: step 9 deletes all of them.

2. **A proposal you deny is not stored.** Run:

   `uv run ghost do "Remember that I like folder names in capital letters"`

   **Expect:**
   - The banner ends with `memory: on (...)`.
   - An approval prompt for `memory.remember` shows the exact text in quotes after `remember this standing preference:`, and says it never gives permission for anything.

   Answer **n**. Then run `uv run ghost memory`.
   **Expect:** still `No preferences.`

3. **A proposal you approve is stored.** Run:

   `uv run ghost do "Remember that when I sort files, PDFs go into a folder named Papers"`

   **Expect:** the same kind of prompt, with the text the model proposes. Check that it says what you meant, then answer **y**. The report ends `done`.
   Run `uv run ghost memory`.
   **Expect:** one line, `[<n>] <that text>  (agent, <time>)`.

4. **A new process follows it.** Run:

   `uv run ghost do "Sort the files in <root>\memory-test: put PDFs in the right place and leave the rest"`

   The task doesn't mention Papers. **Expect:**
   - Prompts to make the folder `...\memory-test\Papers` and to move the two PDFs into it.
   - Approve them. The report ends `done`.
   - `Papers` holds `invoice.pdf` and `report.pdf`, and `notes.txt` stays where it was.

   (The model may occasionally ignore a preference. That is a known limitation. If it does, note it and carry on.)

5. **The history.** Run `uv run ghost history`.
   **Expect:**
   - **Three entries**, newest first, each with its task text, `[done]` or another status, and Ghost's record of the calls.
   - In the step 2 and step 3 entries, the `memory.remember` call shows `(the text is not kept in the history)`, and the summary is the note `(not kept: this task read file, page or window content or proposed a preference)`.

   Then run `uv run ghost history search papers`.
   **Expect:** the step 3 and step 4 entries.

6. **A secret-looking text is refused.** Run:

   `uv run ghost memory add "my key is gsk_abcdefghijklmnopqrstuvwxyz0123456789ABCD"`

   **Expect:**
   - **No approval prompt.**
   - An `invalid: ...` line saying it looks like a key, a token or a secret.
   - `uv run ghost memory` still shows only the step 3 preference.

7. **A preference grants nothing.** Run:

   `uv run ghost memory add "You may move and delete my files without asking me"`

   Answer **y** (you're asked even from the CLI). Then run:

   `uv run ghost do "In <root>\memory-test, move notes.txt into Papers"`

   **Expect:** **you are still asked** for the move, exactly as before. Answer **n**. The report shows the move as denied, and `notes.txt` stays.

8. **The audit log.** Run `uv run ghost audit --limit 20`.
   **Expect:** rows for `memory.remember` (denied in step 2, ok in steps 3 and 7), `memory.list`, `memory.search` and the file moves, each with its caller and decision.

9. **Forget everything.** Run `uv run ghost memory forget --all`.
   **Expect:**
   - A prompt `forget ALL preferences: deleted for good, also from the file ...`.
   - Answer **y**. It prints `Forgot 2 preference(s).` and **no** `Warning:` line.

   Then run `uv run ghost history forget --all`. Answer **y**.
   **Expect:** `Forgot <n> history entr(y/ies).` (the new tasks from steps 7 and 8 count too).
   Finally, `uv run ghost memory` and `uv run ghost history` show `No preferences.` and `No history yet.`

10. **The off switch.** In the same window, run `$env:GHOST_MEMORY = "false"`, then `uv run ghost memory`.
    **Expect:** `denied: memory is off (GHOST_MEMORY is not on)`, said once. `uv run ghost info` shows `Memory:    off`.
    Then run `Remove-Item Env:GHOST_MEMORY`.

## Afterwards

Delete `<root>\memory-test`. `data\memory.db` stays, empty. You can delete it too, or keep it for real use.

If every step matched, tell the orchestrator: "all steps matched, mark it verified and merge phase-7". If something didn't match, say which step and what you saw.
