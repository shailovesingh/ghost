# Phase 8b spike: can the model-facing half run in a Windows AppContainer?

**Status:** measured on the dev machine (Phase 8a, 2026-12-23): the file and cost part by the developer agent (the default run, no network), the full run, with the network part, by the orchestrator (D25). Result: files isolated, loopback blocked, TLS to the model host works. Only a bare Python was run inside the container, not yet the model-facing half. This is a measurement and a recommendation, not a design. The owner decides 8b after reading it.

## 1. The question

Ghost's model-facing half is LangGraph and its ~26 packages, the `openai` SDK and prompt building (risk R12: a bug in a big dependency runs with your rights today). Can that half run in a Windows **AppContainer** that has network access and **no access to your files**, while the executor (the security boundary) stays outside it?

## 2. How it was measured

`tools/spikes/appcontainer_probe.py` (outside `src/`, imported by nothing). It copies this machine's Python (stdlib only, no `site-packages`) into a temporary folder, creates a throwaway AppContainer profile with the single capability `internetClient`, grants the container read and execute on **that temporary copy only** (one `icacls` call), starts the copy inside the container and runs a small script that tries to read, write and list places. The **same script is run once without the container** as the control, because a check that can never succeed proves nothing. It always deletes the profile and every folder it made, and prints paths with the user profile replaced by `%USERPROFILE%`.

- It created one made-up folder with one made-up file (random content) under the user profile, and deleted it afterwards. It changed no permission on any real folder.
- The developer ran the file and cost part, which touches no network (the probe's default), 5 timed starts each. The orchestrator ran the full probe with `--network` (loopback to a listener the probe opens itself, and a TLS handshake with the model host, closed right after it is made: no key and no request is sent; this part is opt-in, so a plain run touches no network).
- Clean-up was checked after the run: no `ghost-probe-*` folder left in the temp folder or the profile, no folder under `%LOCALAPPDATA%\Packages`, no registry mapping under HKCU (the probe checks the last two itself, before and after `DeleteAppContainerProfile`).

## 3. Results (Windows 11, Python 3.12.12, one dev machine, one run of the probe)

| Check | Without the container (control) | Inside the container |
|---|---|---|
| Read the made-up file in a folder under the user profile | **works** | **denied** (`PermissionError`) |
| List that folder | works | **denied** |
| Write a file in that folder | works | **denied** |
| List the user profile root | works (134 entries) | **denied** |
| Read a file in its own granted folder (the temporary copy) | works | works |
| Write in its own granted folder (read and execute only were granted) | works | **denied** |
| Read a system file (`drivers\etc\hosts`) | works | **works** (see 4) |
| Connect to a listener on `127.0.0.1` | works (connected in 14 ms; orchestrator's second run) | **blocked** (`TimeoutError` after 3,015 ms; orchestrator's run) |
| TLS handshake with the model host (no request, no key) | works (TLSv1.3, 229 ms; orchestrator's second run) | **works** (TLSv1.3, 137 ms; orchestrator's run) |

| Cost | Measured |
|---|---|
| Copy of Python (stdlib only) | 35.8 MB, 578 files, 0.5 s |
| Create the profile | 16 ms in the developer's run, **42 ms** in the orchestrator's full run |
| Delete the profile | 5 ms in the developer's run, **12 ms** in the orchestrator's full run; nothing left behind in either |
| `icacls` grant on the 578-file copy | 0.4 s (an estimate for a 7,838-file, 208 MB `site-packages` is about 5 s if the time is linear: **not measured**) |
| Start `python -I -S -B child.py` and run it to exit, outside the container | median 0.134 s (first run 0.92 s: cold start) |
| The same inside the container | median 0.14 s (all five runs 0.138 to 0.159 s) |

So: the container really does stop reads, writes and listing under the profile, the control proves the test could fail, and starting inside it costs about the same as starting outside it (within noise of this single machine). Output from the child came back through an inherited anonymous pipe, which is therefore a working channel from the sandboxed process to the executor.

## 4. What this does and does not show

- **Shown (measured):** file isolation of the user profile; a read-only grant on one folder; cheap start and profile life cycle; clean deletion; stdout through an inherited pipe.
- **Shown (orchestrator's run, 2026-12-23):** `127.0.0.1` is blocked inside the container (timed out) and TLS to the model host works. Both match the documented AppContainer behaviour.
- **System files stay readable.** `read_a_system_file` worked: an AppContainer can read what "ALL APPLICATION PACKAGES" can read (most of `C:\Windows`, `C:\Program Files`). That contains no owner data, but the sandbox is not "sees nothing"; it is "cannot see the owner's profile and files".
- **The environment is inherited.** The probe passes the parent's environment to the child. A real 8b launcher must build the child's environment from scratch (no `GROQ_API_KEY` in it unless the design puts the key there on purpose; see 6).
- **Not measured at all:** LangGraph, `openai`, `pydantic` and `sqlite3` running inside the container (needs their files readable: a copy of `.venv`'s packages, 7,838 files, 208 MB, or an ACL grant on `.venv` itself, which touches a real folder); `tasks.db` access (the checkpoint database); input to the child (only output was measured; the same kind of inherited pipe works both ways); behaviour with antivirus products other than the machine's default one; Windows 10 and Home vs Pro differences; Linux (no AppContainer; the equivalent is a separate design: user namespaces or bubblewrap, a Phase 1c-and-later question).

## 5. Alternatives (not measured here; from the documented behaviour of each)

| Option | What it stops | What it costs | Verdict |
|---|---|---|---|
| **AppContainer** (measured above) | Reading and writing the owner's files; per-capability network | A profile per run; ACL grants for what it must read; a launcher with `CreateProcessW` and `SECURITY_CAPABILITIES` (ctypes, no admin) | Best fit for "network yes, files no" |
| **Low-integrity token** (`CreateRestrictedToken` or a Low integrity level) | Writes to anything at Medium integrity or above | Cheap; no ACL work | **Does not stop reads.** Low integrity blocks "write up", not "read up" by default, so the owner's files stay readable and can be sent out. It does not meet the goal |
| **A separate local Windows user** | Everything the other user's ACLs deny, strongly | Needs administrator rights to create the account, a stored password, `CreateProcessWithLogonW`, a second profile and desktop session to manage; UI Automation across users is awkward; no per-capability network control | Heavy for a personal tool; setup friction is high |
| **Job object only** | Process count, memory, killing the tree | Trivial | Not isolation; useful together with the others |

## 6. Recommendation for 8b

**Plan 8b, with a go/no-go first step; do not build it yet.** What is measured (file isolation, loopback blocked, TLS working, a cheap start, clean profile deletion) supports planning it. It does **not** yet show that the model-facing half runs inside the container: only the standard library of a bare Python ran. LangGraph, `openai` and `pydantic` (native extensions in `site-packages`: `pydantic_core`, `jiter`), `sqlite3` and the checkpoint database, and a read-only package copy were not tried. So the plan's first step is the test, and it decides:

> **Go/no-go first step:** inside the container, from a read-only copy of the packages, import and run `openai`, `langgraph` and `pydantic` with no key and a fake transport. If it fails, stop and re-plan (for example, relay the model call through the outside half and keep only prompt building inside).

If it passes, the design points are:

1. **What goes inside:** only the model-facing half: building the prompt, calling the model, LangGraph. **Everything that acts stays outside**: the executor, the policy, the approver, the audit log, every tool, `memory.db`, `tasks.db`. The sandbox asks the executor for each tool call over an inherited stdio pipe (JSON lines), exactly as it calls `executor.execute(..., caller="agent")` today. The executor already treats everything from that side as untrusted (D21 and the architecture rules), so the split adds depth without changing a rule.
2. **The key:** the model API key is the one secret the sandboxed half needs. Prefer the executor-side process making the model request (the sandbox sends the messages, the outside half adds the key and relays the reply). Then the sandboxed process holds no key, and a bug in a dependency can neither read your files nor your key. The cost is one more message type on the pipe and the model call no longer being inside the sandbox; TLS to the model host works from inside the container, so both are possible: "key inside the box" (simple) and "key outside" (stronger). Decide this in the 8b plan.
3. **Packages:** run from a Ghost-owned, read-only copy of the packages the half needs (not `.venv` itself), so no ACL changes on a real folder. A first start copies it (about 0.5 s per 36 MB measured, so a few seconds for 208 MB); later starts reuse it. This is an 8b design item, not measured.
4. **Honest limits to write into 8b:** system files stay readable; the sandboxed half can still talk to the model host (and any host if `internetClient` is granted: AppContainer cannot filter by host); the guarantee is "a compromised dependency cannot read or write the owner's files or the executor's databases", not "cannot send anything anywhere".
5. **Do not:** build it for Linux in 8b (different mechanism); grant anything on a real folder; add a shell tool "to make the launcher easier".

The loopback row came out **blocked**. Had it shown `127.0.0.1` reachable, the sandbox could have reached the UI server and any other local listener, which would weaken the whole idea; the fallback then would be the "key outside, no network at all inside" variant (omit `internetClient`, relay the model call through the outside half), which this probe can test by dropping the capability. One caution: a `TimeoutError` on Windows means the connection was **dropped**, not refused; that is what AppContainer loopback isolation does, and it is the control (below) that shows the same connect succeeding outside the container.

## 7. The network part, and its control

Run by the orchestrator with `uv run python tools/spikes/appcontainer_probe.py --network`. The probe passes the same network checks to the **control** (the same script outside the container), so each "blocked" and "works" above has a counterpart that shows the check can succeed. The control's two results are in the orchestrator's output (`control_without_container.result.connect_127_0_0_1` and `.tls_handshake_with_model_host`); the developer's copy of that output was not available when this page was revised, so those two cells say where to read them instead of repeating numbers that were not seen.

| Network row | Without the container (control) | Inside the container |
|---|---|---|
| `connect_127_0_0_1` | works: connected in 14 ms (second run) | blocked: `TimeoutError` after 3,015 ms |
| `tls_handshake_with_model_host` | works: TLSv1.3 in 229 ms (second run) | works: TLSv1.3 to `api.groq.com` in 137 ms, no request and no key sent |

A second run with `--network` (orchestrator, 2026-12-23, after fix round 1) repeated the result inside the container: `127.0.0.1` blocked (`TimeoutError` after 3,015 ms), TLS works (TLSv1.3, 180 ms); profile create 44 ms, delete 11 ms, nothing left behind.
