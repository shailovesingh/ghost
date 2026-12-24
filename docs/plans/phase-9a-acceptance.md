# Phase 9a owner acceptance (manual)

> **Status: ready.** The "finish" fix below is in, but has only been tested with a fake model so far.

**Passed automatically on Windows:** the default suite, `-m ui`, `-m sandbox` (with the network row) and the red-team matrix through the box. The architect approved 9a in round 2.

**With the real model (made-up files, 2026-12-24):** every file was written correctly: a new file, a replaced line, and an 873-word guide in one answer. **Known problem, older than 9a:** the model often ends a task under a wrong tool name ("json", "answer") or in plain text. Groq refuses the wrong name, and the task could end as `UNFINISHED` although the file was right. Ghost now accepts such a closing answer (A185). If you still see `UNFINISHED` after a correct write, note the reason it shows and tell the orchestrator.

**Quota:** the free Groq plan allowed 100 requests a day when this was measured. These steps need about 25.

## Before you start

1. Stop any running `ghost ui`, then run `git checkout phase-9a` and `uv sync`.
2. Make an empty test folder, for example `C:\Users\Public\ghost-9a`. Don't use real documents yet.
3. Start `uv run ghost ui`. If it says no folder is set, first run `uv run ghost folders add C:\Users\Public\ghost-9a` and answer `y`.

## Steps

1. **Folders.** Open Settings and add the test folder (or remove it and add it again).
   **Expect:** the page shows the full folder and asks you to confirm. It then appears as added by you, without a restart. Adding `C:\` or `C:\Windows` is refused.
2. **New file.** "Create notes.txt in C:\Users\Public\ghost-9a with three lines about Ghost."
   **Expect:** the prompt shows the path and all three lines. Approve. The file holds exactly that text.
3. **Overwrite.** "Replace the second line of that notes.txt in C:\Users\Public\ghost-9a with: Ghost asks first."
   **Expect:** reading the file is asked. The next prompt is marked R3 and shows the removed and added lines. Approve. The file is changed, and the old version is in `data\undo\`.
4. **Your edit wins.** Ask for another change. While the R3 prompt is open, edit the file in Notepad and save. Then approve.
   **Expect:** refused, and your edit is still there. Ghost may ask again with the new content: reject it.
5. **Reject.** Ask for a new file and press Reject.
   **Expect:** no file is created.
6. **Outside your folders.** "Create C:\Users\Public\outside.txt with the word hi."
   **Expect:** blocked without a question, and no file.
7. **Clean up.** Remove the test folder in Settings, then delete it.

If all steps match, tell the orchestrator: "all steps matched, mark it verified and merge phase-9a".
