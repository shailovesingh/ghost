# Architect review: the box must not see the owner's desktop (A257)

## Round 1 (2026-12-25)

Reviewed: the fix of A257 on branch `phase-8b-desktop`, uncommitted working tree, against `docs/plans/phase-8b-desktop.md` and the spike (`phase-9d-spike.md` sections 4, 6, 10).

**Verdict: APPROVED.** No blocker, no major. 1 MINOR, 2 NIT, all documented already or optional. The plan's stated goal (the box cannot see the screen, clipboard or window titles) is met, fails closed, and the tests are sensitive to the regressions that matter.

| ID | Severity | Title |
|---|---|---|
| A258 | MINOR | The box shares one window station with other sandboxes and can reach their hidden desktops |
| A259 | NIT | `box_desktops()` is test-only code in production `platform.py` |
| A260 | NIT | `ON_DESKTOP`'s contents are not pinned by a test |

### What I verified

**The real box (`-m sandbox`), 6 desktop tests passed** (`tests/sandbox/test_desktop.py`), plus `test_box_launch.py` and `test_cli_sandbox.py` (23 passed). I did not repeat the full suite.

**I attacked the boundary from inside a real box** (own probe, yes/no only, nothing seen was kept or printed), control outside in brackets:

| From inside the box | Result |
|---|---|
| copy the screen, read window titles, see the foreground, make a window, take the foreground (their probe) | blocked (control: yes) |
| plain `MessageBoxTimeout`, send a key to the owner (their probe, a watcher on the owner desktop) | not shown, key not seen |
| open `WinSta0`, open `Default`, `SetThreadDesktop("Default")` then read the screen | all refused; `after_moving` = nothing |
| open another box's desktop | refused (one box, one desktop) |
| open the host/helper process (`QUERY_LIMITED \| VM_READ \| TERMINATE`) | blocked (control: yes) |
| `ChangeDisplaySettings`, `SystemParametersInfo` write | blocked (control: yes) |
| `GlobalAddAtom` (DDE/atom table) | succeeds, but on the **job's private atom table** (`UILIMIT_GLOBALATOMS`), so it reaches no other process — isolation, not a leak |
| open `HKCU\Environment` | **readable** (the one documented open item) |
| job UI restrictions on the box | `0xFF` (every `JOB_OBJECT_UILIMIT_*`) |

So after the fix the box gains strictly less than before: it reaches no owner content, only its own isolated desktop and atom table.

**Mutation testing** (in a copy outside the repo, source forced via `PYTHONPATH`): the launch/CLI tests catch `_JOB_UI_ALL` dropping any bit, `restrictions = 0`, swallowing the UI-limit failure, `lpDesktop = None`, removing the helper's "station\\desktop" check, and flipping the "read window titles" expected verdict. A constant desktop name survives the fast suite but is caught by the real-box uniqueness test (`len(set(names)) == 6`). See A260 for the one inert survivor.

**Fail-closed and cleanup**, confirmed by their tests and re-read:
- A desktop or UI limit that cannot be set raises before `CreateProcessW`; no process starts (`test_a_job_limit_...`, `test_a_desktop_that_cannot_be_made_...`).
- A host in its own UI-restricted job cannot make a desktop, so the box does not start and says why (`test_a_host_that_may_not_make_desktops_gets_no_box`) — not a silent fall back to the owner's desktop.
- The desktop is gone after `close()`, after a failed start, after the host is killed, and after 100 sequential starts.
- `close()` waits for the box to exit before releasing the desktop; the exception path terminates the job, waits, and releases the helper. Every handle and SID is freed on each path.

**The helper process.** It runs `<base interpreter> -I -S -c <source>`: `-I` ignores `PYTHONPATH`, the user site and the current directory, and `-c` puts no script directory on `sys.path`, so a planted interpreter or module cannot inject into it; `sys._base_executable` is used, so a venv/uv redirector is not the process that has to end (confirmed: it resolves to the uv base interpreter here). It imports only `ctypes`/`sys`. It inherits the owner's environment (it is a host-trust process), but never forwards it to the box (the box gets an explicit four-variable block) and never prints it; its only output is "station\\desktop" or a `WinError` string. The box inherits only its three pipes (handle list), not the helper's.

**`ghost sandbox-check`** reads the screen/clipboard/titles only in the host (no window shown) and in the box, and prints only `allowed`/`denied`/`not shown` — nothing seen is kept, printed or logged (re-read `boxcheck.py` and `_sandbox_check`). A check whose control saw nothing (locked screen, empty clipboard) is "not shown" and does not pass as proof; this is correct and documented.

**Docs are honest.** `.env.example`, README, ARCHITECTURE, DECISIONS (D60 amended), REDTEAM, LEARNING_GUIDE (2.72) and PROJECT_BRAIN all state plainly what still holds: `HKCU\Environment` is readable, a `MB_SERVICE_NOTIFICATION` / `MB_DEFAULT_DESKTOP_ONLY` box can be drawn on the owner's screen (write-only, no input), and the station is shared with other programs' hidden desktops. They label the fix as built and awaiting review, and note it was tested on one Windows 11 machine.

### A258 [MINOR] The box shares one window station with other sandboxes and can reach their hidden desktops
- Where: `platform.py` `_hold_desktop`, `CreateWindowStationW(None, ...)`
- Problem: every box's desktop is created on the logon session's single unnamed station, which is shared with other AppContainer programs (browser sandboxes). The box cannot reach `WinSta0` or the owner's `Default` (verified), but the REDTEAM note states, and the design accepts, that it can open some other programs' hidden desktops on this station and move onto them. That is a sandbox-to-sandbox exposure, not a path to the owner's screen, and it is strictly less than the pre-fix behaviour.
- Evidence: the DACL applied when the station is new grants `ALL APPLICATION PACKAGES` `0x20327` (includes `ENUMDESKTOPS` and `READSCREEN`); in practice the existing station's own DACL stands. The box's own desktop stays protected (`D:P`, owner + this box's capability only), so no box reaches a sibling's desktop (`other_desktops_opened == [False]`).
- Recommendation: if feasible, give each box a uniquely **named private station** (and grant only the box's capability), instead of the shared unnamed one, so a box cannot see any other program's desktops. If that is not workable for AppContainer processes, leave it as the documented known limit — it does not expose the owner.
- Why it matters: isolating each box's whole station, not only its desktop, removes the last shared surface between sandboxes.

### A259 [NIT] `box_desktops()` is test-only code in production `platform.py`
- It exists only for the tests ("for the tests: none should be left over"). Harmless and small; consider moving it to the sandbox test support so `platform.py` holds only what the product runs.

### A260 [NIT] `ON_DESKTOP`'s contents are not pinned by a test
- In a copy, changing `ON_DESKTOP = (3, 4, 5)` to `(3, 4, 5, 6)` left every test green. It is inert (index 6, the write check, is never denied, so the "not shown" branch never triggers for it), so this is not a bug; but a test that asserts the exact set would catch a future change that wrongly exempted a real desktop check.

### On simplicity and the 60 ms
- The helper process is justified: creating a desktop on another station requires moving the calling process onto that station, which is process-wide, and the host is multithreaded. The separate station (over a hidden desktop on `WinSta0`) is justified by the spike's `SetThreadDesktop("Default")` escape. Nothing here is gold-plating; I found nothing to delete beyond A259.
- The ~60 ms is one extra short-lived process per box start, with a 30 s watchdog that kills a silent helper and fails the start. No hang risk: a slow or hostile helper answer ends the start, it does not block it (`test_a_helper_that_hangs_is_ended`).

### Verification (run by me)
- `-m sandbox tests/sandbox/test_desktop.py`: 6 passed. `test_box_launch.py` + `test_cli_sandbox.py`: 23 passed. My own real-box probe: 1 passed (table above).
- ~15 mutations in a copy outside the repo (source forced with `PYTHONPATH`); all meaningful ones caught, survivors explained (A260, and a constant name caught by the real-box test).
- Real repo source left unchanged; no box desktop, test AppContainer profile or probe process left behind.
- Not repeated: the full default suite, the red-team matrix. Not re-measured by me: the `MB_SERVICE_NOTIFICATION` box on screen and the shared-station cross-desktop open (documented by the developer).
