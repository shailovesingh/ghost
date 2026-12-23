# Phase 8b spike: can the model-facing half run in a Windows AppContainer?

**Status:** measured on the dev machine by the developer agent (Phase 8a, 2026-12-23), **network part run by the orchestrator on 2026-12-23** (D25): loopback blocked, TLS to the model host works. This is a measurement and a recommendation, not a design. The owner decides 8b after reading it.

## 1. The question

Ghost's model-facing half is LangGraph and its ~26 packages, the `openai` SDK and prompt building (risk R12: a bug in a big dependency runs with your rights today). Can that half run in a Windows **AppContainer** that has network access and **no access to your files**, while the executor (the security boundary) stays outside it?

## 2. How it was measured

`tools/spikes/appcontainer_probe.py` (outside `src/`, imported by nothing). It copies this machine's Python (stdlib only, no `site-packages`) into a temporary folder, creates a throwaway AppContainer profile with the single capability `internetClient`, grants the container read and execute on **that temporary copy only** (one `icacls` call), starts the copy inside the container and runs a small script that tries to read, write and list places. The **same script is run once without the container** as the control, because a check that can never succeed proves nothing. It always deletes the profile and every folder it made, and prints paths with the user profile replaced by `%USERPROFILE%`.

- It created one made-up folder with one made-up file (random content) under the user profile, and deleted it afterwards. It changed no permission on any real folder.
- Run with `--no-network` by the developer: `uv run python tools/spikes/appcontainer_probe.py --no-network` (5 timed starts each). The loopback and TLS checks are skipped there and are marked **pending** below.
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
| Connect to a listener on `127.0.0.1` | not run | **blocked** (timed out after 3 s; orchestrator's run) |
| TLS handshake with the model host (no request, no key) | not run | **works** (TLSv1.3, 137 ms; orchestrator's run) |

| Cost | Measured |
|---|---|
| Copy of Python (stdlib only) | 35.8 MB, 578 files, 0.5 s |
| Create the profile | 16 ms (one run; 21 ms in an earlier run) |
| Delete the profile | 5 ms; nothing left behind |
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

**Build it, but keep it small.** The two network rows now say "loopback blocked, TLS works" (orchestrator's run, 2026-12-23), the condition this recommendation set.

1. **What goes inside:** only the model-facing half: building the prompt, calling the model, LangGraph. **Everything that acts stays outside**: the executor, the policy, the approver, the audit log, every tool, `memory.db`, `tasks.db`. The sandbox asks the executor for each tool call over an inherited stdio pipe (JSON lines), exactly as it calls `executor.execute(..., caller="agent")` today. The executor already treats everything from that side as untrusted (D21 and the architecture rules), so the split adds depth without changing a rule.
2. **The key:** the model API key is the one secret the sandboxed half needs. Prefer the executor-side process making the model request (the sandbox sends the messages, the outside half adds the key and relays the reply). Then the sandboxed process holds no key, and a bug in a dependency can neither read your files nor your key. The cost is one more message type on the pipe and the model call no longer being inside the sandbox; if the pending TLS row works, the choice is between "key inside the box" (simple) and "key outside" (stronger). Decide this in the 8b plan.
3. **Packages:** run from a Ghost-owned, read-only copy of the packages the half needs (not `.venv` itself), so no ACL changes on a real folder. A first start copies it (about 0.5 s per 36 MB measured, so a few seconds for 208 MB); later starts reuse it. This is an 8b design item, not measured.
4. **Honest limits to write into 8b:** system files stay readable; the sandboxed half can still talk to the model host (and any host if `internetClient` is granted: AppContainer cannot filter by host); the guarantee is "a compromised dependency cannot read or write the owner's files or the executor's databases", not "cannot send anything anywhere".
5. **Do not:** build it for Linux in 8b (different mechanism); grant anything on a real folder; add a shell tool "to make the launcher easier".

Had the loopback row shown `127.0.0.1` **reachable**, stop and re-plan: the sandbox could reach the UI server and any other local listener, which weakens the whole idea; the alternative is the "key outside, no network at all inside" variant (omit `internetClient`, relay the model call through the executor's side), which this probe can test by dropping the capability.

## 7. How the network part was run

The orchestrator runs (this sends **no key and no request**: a listener on `127.0.0.1` that the probe opens itself, and a TLS handshake that is closed right after it is made):

```
uv run python tools/spikes/appcontainer_probe.py
```

and pastes the two rows `connect_127_0_0_1` and `tls_handshake_with_model_host` of `in_container.result` here (the control run shows what the same checks do without the container). Expected, from the documented behaviour and **not yet verified**: loopback is refused inside the container and the TLS handshake succeeds.

| Network row | Result |
|---|---|
| `connect_127_0_0_1` inside the container | blocked: `TimeoutError` after 3,015 ms (orchestrator, 2026-12-23) |
| `tls_handshake_with_model_host` inside the container | works: TLSv1.3 to `api.groq.com` in 137 ms, no request and no key sent (orchestrator, 2026-12-23) |
