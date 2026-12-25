# Phase 9e step 1: the Recycle Bin and the reader box

**Status:** measured 2026-12-25 on one machine (Windows 11 Home Single Language, 10.0.26300.10251, Python 3.12.12, expat 2.7.3, pypdf 7.4.2). Nothing in `src/`, `pyproject.toml` or `uv.lock` changed.

| Test | Recommendation |
|---|---|
| A. Recycle Bin (`fs.trash`) | **GO WITH CONDITIONS.** Windows does delete for good without a word; two walls stopped it in every case measured |
| B. Reader box | **GO WITH CONDITIONS.** It starts in about 0.3 s and the limits hold. It needs an AppContainer profile of its own |

Probes (not part of Ghost):

```bash
uv run --no-sync python tools/spikes/bin_probe.py --oversize                        # about 30 s
uv run --no-sync python tools/spikes/reader_probe.py <folder with pypdf installed>  # about 90 s
```

## Findings

| ID | Finding |
|---|---|
| A277 | A file larger than the bin's quota is **deleted for good, with success and no message**, by `SHFileOperationW` with `FOF_ALLOWUNDO` and by `IFileOperation` with `FOFX_RECYCLEONDELETE \| FOFX_EARLYFAILURE`. The progress sink's "recycle if possible" flag is **set** for it, so the flag alone is not enough |
| A278 | Not measured, by design of the bin: recycling a file that fits the quota but not the space left can push older items out for good. Trying it would risk the owner's items |
| A279 | A box can **open another box of the same AppContainer profile for reading and writing its memory**, although their capabilities differ. A reader under `Ghost.AgentBox` could take over the agent box |
| A280 | pypdf cannot read AES-encrypted PDFs without `cryptography`, also those with an empty password (the usual "no copying, no printing" protection) |

**A279 also concerns what is built (8b, D59).** Two agent boxes that run at the same time (for example `ghost ui` and `ghost do`) share the profile `Ghost.AgentBox`. By this measurement a hijacked one could write into the other's memory and so reach that task's folder. The host still trusts no box, so the walls that decide and act are not affected. Measured with probe processes, not with two real agent boxes. It needs its own decision.

## A. Recycle Bin

### Method

Every delete call ran in a child process **started on a hidden desktop**, so no dialog could reach the owner's screen. A visible window there means Windows wanted to ask; the parent then ended the child. A sink that returns `E_ABORT` from `PreDeleteItem` shows what Windows intends without deleting anything. Only made-up files were deleted. The bin was never emptied; own items were found by their exact original path and renamed back. Before and after: **2 items, 13,739,391 bytes**, unchanged. Quota here: 25,595 MB, `NukeOnDelete` 0, no `NoRecycleFiles` policy. The too-big file was sparse (no disk space).

### Results

`flag` is `TSF_DELETE_RECYCLE_IF_POSSIBLE` as the sink saw it.

| Case (`IFileOperation`) | flag | Result |
|---|---|---|
| Normal, odd name (Unicode, `$R`, `&`, `%`, leading space), read-only | set | In the bin |
| One of two hard-link names | set | In the bin; the other name stays |
| Open elsewhere without delete sharing | set | Error `0x80270027`, file stays |
| Open elsewhere with delete sharing; Ghost's R5 handle held | set | In the bin; the R5 handle then names the `$R` file |
| Path of 345 characters | **not set** | Refused by the sink, file stays |
| Same with `\\?\` | - | Windows does not accept the path (`0x80070057`) |
| `subst` drive (no bin; `SHQueryRecycleBinW` fails) | **not set** | Refused by the sink, file stays (refusal only) |
| No `FOF_ALLOWUNDO` (control) | not set | Refused by the sink |
| **Larger than the quota** | **set** | **Deleted for good**, `S_OK`, `PostDeleteItem` reports no new item |
| Larger than the quota, plus `FOF_WANTNUKEWARNING` | set | Windows opens a "Delete File" dialog; child ended; **file stays** |
| Normal, plus `FOF_WANTNUKEWARNING` | set | In the bin, no dialog |

`SHFileOperationW` behaves the same (too big: silent delete with return 0; with `FOF_WANTNUKEWARNING`: dialog) and reports neither an intent nor a new item. Do not use it.

### Verify and restore

`PostDeleteItem` gives the new item's path (`$Recycle.Bin\<sid>\$Rxxxxxx.ext`). The `$I` file next to it (version 2: 8 bytes version, 8 size, 8 time, 4 name length, UTF-16 path) named the original path in every case. Renaming `$R` back with `os.rename` (which never overwrites on Windows) and removing `$I` restored exactly that item and put the count back.

### Conditions for `fs.trash`

1. `IFileOperation`, flags `FOF_ALLOWUNDO | FOFX_RECYCLEONDELETE | FOFX_EARLYFAILURE | FOF_SILENT | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_WANTNUKEWARNING`, in a **helper process on a hidden desktop with a time limit**. A dialog means the time runs out, the helper is ended and the delete is refused. Never in Ghost's own process (the dialog would be on the owner's screen).
2. The sink refuses when the flag is missing.
3. Refuse before asking: drive not fixed; `SHQueryRecycleBinW` fails; `NukeOnDelete` set; policy `NoRecycleFiles` set; no `MaxCapacity` value; **file size plus what the bin already holds is over `MaxCapacity`** (A278); path of 260 characters or more; a cloud placeholder (offline or recall-on-access attribute).
4. Success only if the sink named a new item, `$R` exists, `$I` names the path and the source is gone. If Windows reports success without a new item, say that the file was **deleted for good**.
5. Stdlib `ctypes` (about 60 lines, shown in the probe). **`comtypes` is not justified:** it is only here through `uiautomation`, would become a named dependency, and there is no type library, so the interfaces would be declared by hand anyway.

### Not measured

`NukeOnDelete = 1`, the policy, a USB stick, a network drive (no setting was changed and there was none to use), a OneDrive folder or placeholder (simulating one means registering a sync root), the exact quota boundary, A278. Whether `FOF_WANTNUKEWARNING` warns in those cases is unknown; condition 3 is the wall for them. Say in the prompt and the docs that the bin can be emptied later by Windows (Storage Sense) or the owner, so Undo of a delete can fail.

## B. Reader box

### Method

`platform.start_in_appcontainer` with no capability, a runtime copy built by `sandbox.build_runtime` into a temporary folder, pypdf copied into its `site/`, two throwaway profiles (deleted afterwards, with their folders). `python -I -S -B`, document on stdin, text on stdout. Memory limit 512 MB set on the box's Job right after the start. Documents made by the probe. The extractors in the probe are only large enough to measure with.

### Start-up (median of 6, warm cache; two runs)

| What | First byte | Exit | Peak memory |
|---|---|---|---|
| Nothing | 120-190 ms | 130-200 ms | 7 MB |
| Import `zipfile`, XML, pypdf (15-25, 10-15, 160-240 ms) | 280-380 ms | 290-400 ms | 18 MB |
| Read a small PDF | 290-420 ms | 310-460 ms | 19 MB |

No LangGraph, Pydantic or Ghost module is loaded. The runtime copy (127 MB) took 21-22 s to build. pypdf is 1.9 MB of source; once it is in `uv.lock` the existing copy step takes it along and the changed fingerprint rebuilds the copy. Cold start after a reboot: not measured.

### Reach

Refused: connecting to a listener on 127.0.0.1 (the host's control connected), reading a made-up file outside, listing the profile, writing in the runtime copy, starting `cmd.exe`, opening the host process. **Allowed:** writing in the profile's own folder (`%LOCALAPPDATA%\Packages\<profile>\AC`, every AppContainer has one), and opening a box of the same profile (A279; refused from another profile).

### Limits and failures (no deadlock, no thread left over)

| Case (most with 20 MB waiting on stdin) | Outcome |
|---|---|
| Memory taken in pieces | `MemoryError` at about 500 MB, clean exit |
| Endless loop; never reads stdin | Ended by the 30 s (or 3 s) timer |
| Floods stdout | Ended at 1 MB, 0.2 s |
| Floods stderr | Drained, ended by the timer |
| `exit(3)`, `abort`, access violation, random bytes | Exit code or garbage comes back to the host |

### Hostile documents

| Document | Outcome |
|---|---|
| 1 GB zip bomb (1 MB file) | Streamed with a 64 MB cap per part: refused in 0.3 s. Read in one call: `MemoryError` |
| Billion laughs; quadratic entities | expat refuses (amplification limit) |
| 2 million paragraphs; 3 million tags in one; 1 million deep | 1.7-5 s, up to 300 MB |
| 5,000 sheets; one 1 MB string used 10,000 times | Under 1 s; output capped |
| PDF, 20,000 pages (3 MB) | 8-12 s |
| PDF with looping page tree, self-drawing form, self-pointing xref, 100,000 nested arrays | pypdf stops it, under 0.5 s |
| PDF, 600 MB flate stream; 2 million text operators | pypdf's own limits, 0.3 s and 3-4 s |
| RC4 with empty password; with a password | Read; refused as `password` |
| AES with empty password | `DependencyError` (A280) |

### Conditions

1. **Its own profile** (for example `Ghost.Reader`), with the runtime copy granted to both. Two readers at once share it, so read one document at a time per process; across two Ghost processes this stays a known limit unless each read makes its own profile.
2. The memory limit becomes a parameter of `start_in_appcontainer`, set **before** the process starts (the probe set it just after).
3. Host: a thread writes stdin, a thread drains stderr, the reader of stdout counts and kills at the cap, a timer kills at 30 s.
4. The reader streams XML and caps the uncompressed bytes of each part; it never reads a whole part.
5. The profile's own folder stays writable. Nothing loads code from it (`-I -S`, read-only copy), so accept and write it in REDTEAM.

## What should change in the plan

1. **D80:** "a locked box of its own" must say its own AppContainer **profile** (A279).
2. **D81 and section 3:** the delete runs in a helper on a hidden desktop with `FOF_WANTNUKEWARNING`; add the refusals of condition 3 ("fits" means with what the bin already holds); long paths are refused. "To solve first" is answered.
3. **Section 3, reading:** an AES-encrypted PDF gets its own clear answer ("encrypted, Ghost cannot read it"). Recommended for now; adding `cryptography` is the owner's call, and the plan says one package only.
4. **Section 3, long documents:** the output stops at 1 MB, so the total length is "at least"; each `start` part parses the file again (up to about 10 s for a very large PDF).
5. **Section 5:** the helper for the delete is new code in `platform.py`; no `comtypes`.
6. **A279 for 8b:** decide separately (a profile per task, or one agent box at a time).

## Left behind

Nothing from the probes: both temporary folders, both profiles and their `Packages` folders are removed, the `subst` letter is gone, no extra desktop, the bin as before. pypdf 7.4.2 stays in the session scratchpad only.
