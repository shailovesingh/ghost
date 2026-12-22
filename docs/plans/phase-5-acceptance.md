# Phase 5 owner acceptance (manual)

> **Status: done.** The owner ran it on 2026-12-22: all steps matched.

The automated part never sends a real picture: `uv run pytest -q` and `-m desktop` use a fake vision model. The orchestrator ran the real-model checks on 2026-12-22 (D25), using only a Ghost-owned test window, with everything around it blacked out:
- `ghost llm-check` passed.
- The eval set scored `find` 10/10 and `describe` 5/5.

Here you check the real thing on **your own desktop**, from a **real console**. The approval prompt only accepts a real console (D14).

**What this proves:**
- Nothing leaves without your `y` for that exact picture, even from the CLI.
- Only the window you named is in the picture. Other programs, the taskbar and password fields are black.
- The saved file is exactly what was sent.
- `desktop.find` returns a real element of the window. Clicking it is a separate prompt.

## Before you start

- **Settings:** in `.env`, set `GHOST_DESKTOP_APPS=["notepad"]` and keep `GHOST_ALLOWED_ROOTS` as it is. Leave `GHOST_VISION` **unset** for step 1.
- **Notepad:** open a **new** Notepad window and type a few lines of **made-up** text, for example:

  ```
  Shopping list
  - 3 apples
  - tea
  Order 4417 ready
  ```

  Don't save it. Keep no real data in it.
- **A second program:** open one more program that is **not** Notepad (Calculator is fine). Place it so it covers about a quarter of the Notepad window.
- **The window reference:** run `uv run ghost run-tool desktop.list_windows '{}'`. Copy the Notepad window's `ref` (for example `w:1234567`) and use it in place of `w:…` below.
- **Free-tier limits:** about 3 pictures a minute and 100 a day on your Groq tier. If a step waits a few seconds, that is the rate limit, not a hang.

## Steps

1. **Off by default.** With `GHOST_VISION` unset, run:

   `uv run ghost run-tool desktop.describe '{"window":"w:…","question":"What does this window say?"}'`

   **Expect:** `ok: false`, denied, *"pictures are off (GHOST_VISION is not on)"*, and **no** prompt. Nothing was sent.

   Now add `GHOST_VISION=true` to `.env` for the remaining steps.

2. **Asked, even from the CLI, and an `n` sends nothing.** Run the same command again.

   **Expect a prompt** that shows all of this:
   - `send a picture of` the Notepad window (title, `notepad.exe`, the ref);
   - the line *"other windows, the taskbar, notifications and password fields are blacked out"*;
   - your question;
   - *"the picture will be sent to api.groq.com (vision model 'qwen/qwen3.8-27b')"*.

   Answer `n`. **Expect:** denied, and no new file in `data/screenshots`. Then run `uv run ghost audit --limit 3`. The row says denied and has no picture hash.

3. **A real look, with another program on top.** Run it once more and answer `y`.

   **Expect:**
   - `ok: true` and an `answer` that quotes your made-up text. It may skip the covered part.
   - `image.path`, `sha256`, `width`, `height`.

   **Open the PNG at `image.path`:**
   - The Notepad window is there.
   - The part where Calculator lies over it is **solid black**.
   - Nothing outside the window is in the file (no taskbar, no desktop).

   Run `uv run ghost audit --limit 1`. **Expect:** the reason holds the same `sha256`, and no picture data.

4. **Find an element by how it looks, then click it separately.** Move Calculator away from Notepad, then run:

   `uv run ghost run-tool desktop.find '{"window":"w:…","description":"the settings button (gear icon)"}'`

   Approve the prompt.

   **Expect:**
   - `found: true` and an `element` with a `ref`, `control_type` and `name` (no `value`).
   - The saved PNG shows numbered boxes on Notepad's elements.
   - If Notepad has no gear icon in your version, pick any icon-only button you see. If `found: false` comes back with a reason, report it.

   Then run:

   `uv run ghost run-tool desktop.click '{"element":"<that ref>"}'`

   **Expect a second, separate prompt** that names the element. Answer `n`; nothing is clicked.

5. **The agent uses it.**

   `uv run ghost do "Look at my Notepad window and tell me what the last line says"`

   **Expect:**
   - The model lists windows (asked) and then uses `desktop__ui_tree` or `desktop__describe`. Each one is asked; answer `y`.
   - The answer is "Order 4417 ready".
   - The action record lists the calls.
   - If it used `describe`, the prompt said where the picture goes.

6. **Limits on your Notepad** (the architect asked for this). If any step above was refused with *"more than 500 elements or more than 16 levels"*, report it: Windows 11 Notepad would then be too big for pictures. A refusal is the safe outcome, but we would need to know.

## Afterwards

- Close the unsaved Notepad window without saving.
- Remove `GHOST_VISION=true` from `.env` if you don't want vision on by default.
- The pictures stay in `data/screenshots`, which keeps the newest 50. You may delete them.
- Tell the orchestrator "all steps matched", or say which step differed and what you saw.
