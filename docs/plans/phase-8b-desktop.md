# Fix plan: the agent box must not see or touch the owner's desktop (A257)

**Status:** approved by the owner 2026-12-25 ("fix the box weakness first")
**Branch:** `phase-8b-desktop`
**New dependency:** none

## Problem

Code in the Phase 8b agent box can copy the owner's screen, open the clipboard, read window titles and read `HKCU\Environment` (measured, `phase-9d-spike.md` section 10). It has no network, so only a hostile package in the box could use this, through a model request or an approved call.

## Fix

1. **Every box starts on its own hidden desktop** (`STARTUPINFO.lpDesktop`), made by the host for that box, never shown, closed with the box.
2. **All `JOB_OBJECT_UILIMIT_*` limits** on the box's job.
3. **Fail closed:** if the desktop or a limit cannot be set, the box does not start.
4. **`ghost sandbox-check`** also tries the screen, the clipboard and window titles, outside the box as the control and inside it. It prints only whether each was possible, never what was seen.
5. **`HKCU\Environment` stays readable.** No fix is known. It is written down as a known limit, with the advice to keep no keys in Windows environment variables. Ghost does not change the permissions of that key.

Only `platform.py` calls Win32. Nothing else about the box changes: same process, same folder rights, same protocol.

## Tests

- `-m sandbox`: for the real agent box, with controls: screen, clipboard, window titles, a message box, taking the foreground and sending a key are all refused. A task runs, stops and resumes as before.
- The desktop is gone after `close()`, after a failed start and after the host is killed. Many starts one after the other leave nothing behind.
- Default suite: a failure of each new step means no box and a clear error.
- No test may show a window for longer than a moment, or print or keep anything from the screen or clipboard.

## Not included

The shell (stopped), a second profile, Constrained Language Mode, the service-notification message box (Windows draws it itself; written down as a known limit unless a simple fix is found).
