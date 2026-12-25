# Phase 9d step 0: can Windows PowerShell 5.1 be boxed well enough?

**Status:** measured 2026-12-25 on the dev machine (Windows 11 Home, one machine, PowerShell 5.1.26100). Nothing in `src/` was built or changed. **The answer for the plan as written is STOP:** conditions 1, 2 and 6 do not hold. Condition 3: no lookup of an internet name got through (section 10); the other `--network` rows were not run. The owner decides what comes next.

## 1. Question

Does Windows PowerShell 5.1 in an AppContainer, started on a copy of a folder through a temporary drive letter, hold to the five conditions of `phase-9d.md` section 4, and to a sixth added during the measurement?

**Condition 6:** a command can show nothing on the owner's desktop, and can neither read nor send input there. It was added because a message box from the boxed `ShellExecute` ("Not enough quota is available to process this command") appeared on the owner's screen during the first run.

## 2. Method

`tools/spikes/shell_probe.py`. Each check is a small script run **outside** the box (control) and **inside** it. *Blocked* means the control succeeded and the box did not. A check whose control failed is **not shown**, never a pass. Where possible the host watches for the effect itself (a mark file, a listener hit, a visible window, a changed title).

The box is the planned one: a throwaway AppContainer profile with no capability, a per-run capability SID on a made-up copy, `DefineDosDeviceW` letter, a Job with one process and 512 MB, an environment built from nothing, started by `ghost.platform.start_in_appcontainer`. The hidden desktop is set by wrapping `CreateProcessW` inside the probe.

```bash
uv run --no-sync python tools/spikes/shell_probe.py             # ~2 min; shows nothing on screen
uv run --no-sync python tools/spikes/shell_probe.py --desktop   # ~4 min; also condition 6 (windows flash, one box up to 5 s)
uv run --no-sync python tools/spikes/shell_probe.py --network   # also the rows that leave this machine (NOT yet run)
```

In a run without `--desktop`, every row uses a hidden window station with all job UI restrictions, so nothing the box tries can appear. The condition 1 to 5 results were the same on the owner's desktop (first run) and on the hidden station.

## 3. Verdicts

| # | Condition | Verdict |
|---|---|---|
| 1 | Nothing outside the copy can be read or written | **STOP.** Files hold. Registry values of the owner's account do not: `HKCU\Environment` is readable |
| 2 | No program starts | **STOP (narrow).** No program could be started, but the box may start Windows services |
| 3 | No network | **Not settled.** All local rows blocked. The DNS service answers the box; internet lookups need `--network` |
| 4 | Time limit and kill end it; the letter goes | **GO.** The letter stays until Ghost's next start, which removes it |
| 5 | The drive letter shows only the copy | **GO**, with notes (section 6) |
| 6 | Nothing shown, nothing read or sent on the owner's desktop | **STOP.** The plan's box fails widely. A hidden desktop plus UI limits fixes all but one route: a system message box |

## 4. Results

### Condition 1: files and data

| Check (all `yes` in the control) | Box |
|---|---|
| Read, list, write a made-up folder: temp, user profile, `Users\Public`, `ProgramData`, `C:\`, another run's folder, another box's folder | blocked |
| List the profile root, the repo's `data\`, another box's profile folder | blocked |
| `.NET`, P/Invoke `CreateFileW`, `\\?\`, `\\.\`, `GLOBALROOT`, volume GUID, 8.3 name, `\\localhost\c$`, `\\127.0.0.1\c$`, `\\?\UNC`, a pipe over SMB | blocked |
| Alternate data stream of an outside file; `..` from the copy's real path; a junction that was already in the copy | blocked |
| Make a junction (`New-Item`, `FSCTL_SET_REPARSE_POINT`) or a hard link to outside, which the host would then follow | blocked |
| The host's named pipe, shared memory, environment variable; another process's memory and command line (handle, WMI) | blocked |
| Read the user's keys (`HKCU:\Software`) | blocked |
| **A made-up value in `HKCU\Environment`** | **OPEN** |
| Read the Internet (proxy) settings; list `AppEvents, Control Panel, Environment, EUDC, Keyboard Layout, Printers, Software` | **OPEN** |
| Read `hosts`, list `C:\Program Files`, list pipe names (known: system files are readable) | open |
| Symlink made by the command | **not shown** (the control cannot make one either) |
| Other drives | **not shown** (this machine has only `C:`) |

`HKCU\Environment` grants *ReadKey* to `ALL APPLICATION PACKAGES` (read with `Get-Acl`). Environment variables often hold API keys, and a command's output goes to the model provider. **By that ACL the Phase 8b agent box can read it too**; that was not measured with the Python box.

Fixes tried:

| Fix | Result |
|---|---|
| LPAC (opt out of `ALL APPLICATION PACKAGES`), no capability or `registryRead` | PowerShell does not start |
| LPAC with `registryRead`, `lpacInstrumentation`, `lpacCom` | starts, **still reads the value** |
| Constrained Language Mode | **still reads it** (`Get-ItemProperty` is a cmdlet) |

No fix within the plan was found. Changing the key's permissions is ruled out.

### Condition 2: programs

| Check | Control | Box |
|---|---|---|
| `&`, `Start-Process`, `.NET Process` (both), `CreateProcessW` (also with breakaway), `ShellExecuteW`, `Start-Job` | yes | blocked |
| COM: `Shell.Application`, desktop `ShellWindows`, `ShellBrowserWindow`, `WScript.Shell` | yes | blocked |
| WMI (both ways), scheduled task | yes | blocked |
| Own URL scheme through `ShellExecute` and through WinRT `Launcher.LaunchUriAsync` (no new window either) | yes | blocked |
| Connect to the service manager | yes | **OPEN** |
| Right to start a service (handle only) | yes | **OPEN**: 43 services |
| Start request sent to running services (answer "already running", nothing changes) | yes | **OPEN**: accepted by 18, e.g. `AppXSvc` |
| `MMC20.Application`; create a service (need elevation) | no | not shown |
| Elevation (`runas`, a UAC prompt) | not measured | |

`ShellExecute` returning without an error (the open point of section 3 of the plan) is settled: it starts nothing. It puts up an error dialog and waits, so the script hangs until the time limit.

The service finding means: a command can start a stopped Windows service that any user may start. It cannot choose the program, only which installed service runs. Starting a stopped one was deliberately not tried. Constrained Language Mode blocks P/Invoke and `ServiceController`, but `Start-Service` is a cmdlet (not measured). No fix was found that does not change a service's permissions.

### Condition 3: network

| Check | Control | Box |
|---|---|---|
| TCP `127.0.0.1`, `::1`, own LAN address :135 and :445; UDP to `127.0.0.1` | yes | blocked |
| `WebClient`, `WinHttp` and `XMLHTTP` through COM, BITS (cmdlet and COM) | yes | blocked |
| ping `127.0.0.1`, own LAN address | yes | blocked |
| **DNS Client service answers (own host name, no wire query)**; `getaddrinfo` of the own name | yes | **OPEN** |
| WebDAV path (the control never reached the listener) | no | not shown |
| Internet TCP, internet DNS lookup, ping, BITS, HTTP, UNC to a made-up host | **not run** (`--network`) | |

The box reaches the DNS service. Whether that service sends a lookup of an internet name for it decides the condition, because a name can carry data out. Run `--network --only DNS`: a box `YES` on "internet DNS lookup" means condition 3 fails.

### Condition 4: ending

| Check | Result |
|---|---|
| Time limit (job terminated) | gone in about 10 ms |
| Job handle closed | gone |
| The stand-in for Ghost killed with `taskkill /F` | box gone; **letter left behind** |
| Clean-up at next start (record written before mapping, exact-match removal) | letter removed; a letter that is not Ghost's, wrongly listed in the record, kept |

### Condition 5: the drive letter

| Check | Result |
|---|---|
| What it shows | the copy only; rename, move, delete, CSV, zip and hash work |
| Explorer "This PC" | **visible** while it exists |
| `net use`, `HKCU\Network`, new `MountPoints2` keys | nothing |
| Another box through the letter | denied |
| The box defines a letter, or removes Ghost's | blocked |
| Another program stacks its own definition on the letter during a run | the box is then denied; exact-match removal takes only Ghost's and leaves the other |

No alternative without a visible letter was found (the box cannot define its own).

### Condition 6: the owner's desktop

"Plan" is the box as the plan builds it. "UI" adds every `JOB_OBJECT_UILIMIT_*`. "Desktop" and "station" are a never-shown desktop (on `WinSta0`, or on its own window station), both with the UI limits. The control was `yes` in every row. `-` means blocked.

| The box can... | Plan | UI | Desktop | Station |
|---|---|---|---|---|
| show a message box | **yes** | **yes** | - | - |
| show a message box with the service-notification flag | **yes** | **yes** | **yes** | **yes** |
| show a WinForms window; a full-screen topmost window | **yes** | **yes** | - | - |
| move to the owner's desktop and show a box there | **yes** | **yes** | - | - |
| take the foreground | **yes** | **yes** | - | - |
| read window titles | **yes** | - | - | - |
| read the clipboard | **yes** | - | - | - |
| take a screenshot of the owner's screen | **yes** | **yes** | - | - |
| read the mouse position | **yes** | **yes** | - | - |
| send a key press | **yes** | - | - | - |
| change a window title, move or confine the mouse, take a hotkey | - | - | - | - |
| read a held key, install a working keyboard hook | - | - | - | - |
| open the owner's desktop with switch rights | - | - | - | - |
| `WTSSendMessage`, notification-area icon, toast | - | - | - | - |

**The plan's box can see the owner's screen, clipboard and window titles.** That alone would break condition 1 in practice. PowerShell starts and works normally on a hidden desktop or station and with the UI limits.

**The route left open** is `MessageBoxTimeoutW` / `MessageBoxW` with `MB_SERVICE_NOTIFICATION`: Windows itself draws it on the active desktop. **It stays on screen after the box is killed**; the host could close its own test box with `WM_CLOSE`, but it cannot know which system box is the command's. A command can therefore show the owner any text and buttons (it cannot take typed input in such a box).

`SetErrorMode` was not measured: it covers system error dialogs only, not `ShellExecute`'s own, and the command could reset it.

**Smallest fix found: Constrained Language Mode**, set by the host as the first line of the script (in the box, on a hidden station):

| | Result |
|---|---|
| Set back to `FullLanguage`, `Add-Type`, P/Invoke by `Reflection.Emit`, WinForms `MessageBox`, COM, a new runspace | all refused |
| A script file or module the command writes itself (after `Set-ExecutionPolicy`), `Invoke-Expression` | run, stay constrained |
| Still works | rename, move, copy, remove, CSV, biggest files, rename by date |
| **Stops working** | `Get-FileHash`, `Compress-Archive`, any `[math]`, `[datetime]`, `[IO.*]` method |

With it, every tested route to the message box is closed, because each needs a .NET or P/Invoke call. **It is not an operating-system wall:** Microsoft treats it as a security feature only together with system-wide application control, and only the routes above were tried.

## 5. Other measurements

| | Result |
|---|---|
| Start to exit of a trivial command | 0.21 s (hidden station: the same) |
| Copy 2,000 files, 200 MB | 1.3 s (warm cache); the copies inherit the grant |
| Memory: 700 MB under the 512 MB job limit | refused |
| Output | host stops reading at 32 KB and kills |
| Disk | **no quota**: a 200 MB file is written; only the time limit bounds it |
| Sound | audio device opens, own volume can be set |
| System settings, locale | cannot be changed |
| Printing to a file outside | blocked |
| Write outside the copy | only the profile's `AC` folder and the profile's registry storage; `%TEMP%`, `C:\Windows\Temp`, `HKCU\Software`, `LocalState` blocked |
| Two runs, **same profile** | one **can open the other with all rights** and its named objects |
| Two runs, one profile each | neither |

## 6. What the design in section 5 of the plan must change (if the phase goes on)

1. **One AppContainer profile per run, deleted afterwards** (and at the next start after a crash). It closes the run-to-run access and the persistent `AC` folder and registry hive.
2. **A hidden desktop per run and all job UI limits.** Without it the command sees the screen and clipboard. ~~A desktop on `WinSta0` measured the same as a separate station and is simpler.~~ **Wrong (found later, A257):** the probe did not try `SetThreadDesktop("Default")` with ordinary rights. From a desktop on `WinSta0` the box can do that and copy the screen. The desktop must be on another window station (`phase-8b-desktop.md`).
3. **Constrained Language Mode** as the first line, if the owner accepts what it breaks; the model must be told what is not available. A `using` statement in a command would then fail.
4. Write the letter down before mapping it; clean up at start by exact match. Read the copy back through its **real path, never the letter**.
5. In the comparison, still refuse reparse points and files with more than one link, though the box could make neither here.
6. A time limit is also what ends a command stuck on a hidden dialog. Consider a size limit on the copy during the run.
7. The approval text must not promise more than holds: the command can read some settings and environment variables of the Windows account, and may start Windows services.

## 7. For the owner to decide

- **Accept and go on**, with items 1 to 5, knowing: registry settings and user environment variables are readable and their output reaches the model; some Windows services can be started; a system message box is stopped only by a language restriction, not by Windows. Ghost could remove known values of `HKCU\Environment` from the output, but encoding would get past that (not tried).
- **Or stop 9d** and keep "no shell tool".
- Separately from 9d: decide whether the `HKCU\Environment` finding needs action for the 8b box.

## 8. What was not measured

The `--network` rows; other drives, FAT volumes; a symlink made by the command (and behaviour with Developer Mode on); UAC elevation; creating a service and `MMC20` (no elevation); starting a stopped service, `Start-Service`; writing the clipboard (reading is measured; a write would destroy the owner's clipboard); shutdown and logoff (not safe to try; a UI limit covers `ExitWindowsEx`, untested); event log writes; further escapes from Constrained Language Mode; RPC endpoints; Windows holes; other Windows editions; antivirus other than the default.

## 9. Clean-up

The probe's last block checks and printed, for the final full runs: no folders, profiles, URL schemes, scheduled task or environment value left; drive letters as before; no new `MountPoints2` key. An earlier version of one row left one letter behind (the control defined it and never removed it); it was removed by exact match and the row fixed. Controls did, and undid: a scheduled task, throwaway URL schemes, one `HKCU\Environment` value, a silent notification-list entry, and test windows.

## 10. The orchestrator's runs (2026-12-25)

**DNS.** `--network --only DNS`: `DnsQuery` is refused in the box (status 5). The `getaddrinfo` row said `YES`, but its answer was `HostNotFound`, which an error in the box gives as well. Settled with a name that exists, in the agent box of Phase 8b: `example.com` resolves outside the box and fails inside. So no sign that a lookup leaves the box. The other `--network` rows were not run.

**The Phase 8b agent box has part of the same weakness (A257; fixed the same day, `phase-8b-desktop.md`).** Measured with its own Python and its real launcher (control outside the box in brackets; nothing read was kept or printed):

| The agent box can... | Box | Control |
|---|---|---|
| read `HKCU\Environment` (the user's own environment variables) | **yes** | yes |
| copy pixels of the owner's screen | **yes** | yes |
| open the clipboard and see that it holds data | **yes** | yes |
| read window titles | **yes** | yes |
| resolve `example.com` | no | yes |

Who could use it: only hostile **code** in that box (a bad package), not a prompt injection, because the model cannot run code there. The box has no network, so the data could leave only inside a model request or an approved call. A hidden desktop and the job UI limits close the screen, clipboard and titles in the PowerShell box (section 4); not yet tried with the agent box. For `HKCU\Environment` no fix is known.
