# Phase 8b review: the agent loop in a box (D57-D60)

## Round 1 (2026-12-23)

**Verdict: CHANGES REQUIRED** (6 MAJOR, 8 MINOR, 2 NIT; no BLOCKER)

Reviewed against `docs/plans/phase-8b.md`, `docs/plans/phase-8b-spike.md`, CLAUDE.md and the working tree of branch `phase-8b`. I read every new file in full: `agent/{host,wire,ending,errors}.py`, `box.py`, `sandbox.py` and `boxcheck.py`. I also read the diffs of `graph.py`, `store.py`, `storage.py`, `config.py`, `platform.py`, `__main__.py` and the tests, and the doc changes.

### Verification (run by me)

| Check | Result |
|---|---|
| `uv run ruff check .` / `ruff format --check .` | All checks passed / 171 files already formatted |
| Default suite, 3 groups | `tests/redteam`: 366 passed; `tests -k test_cli` (no redteam/sandbox): 65 passed; the rest: 2295 passed, 1 skipped. **Total 2726 passed, 1 skipped** (matches the report) |
| `-m sandbox tests/sandbox` (throwaway profiles) | 7 passed, 1 skipped (the network row, D25). Afterwards there is no `ghost*` folder under `%LOCALAPPDATA%\Packages`, no `ghost*` moniker under HKCU `AppContainer\Mappings` and no `python.exe` left running |
| Probes (scratch files in the session temp folder, deleted after) | 8 protocol probes against the real `BoxHost` and executor through the red-team `Rig`/`ScriptedBox`. One throwaway AppContainer link probe (profile created and deleted, folders removed). Outputs are quoted under the findings |

Not run, as instructed: `-m llm`, `-m vision`, `GHOST_TEST_NETWORK=1`, `ghost sandbox-check` or `ghost do` against the real data folder, and the full matrix under `-m sandbox`.

### What is good

- **The seam is clean.** `graph.py` no longer imports the executor (only under `TYPE_CHECKING`). Every old test passes through `LocalHost`. The 12 parity scenarios compare the report, the audit view and the `task.end` counts between `LocalHost` and `BoxHost`, which is the right test for a refactor like this.
- **The core token wall holds.** A held call is named by a random token. It is asked at most once and committed at most once, and the executor decides again at commit. Forged, stale, reused, never-asked and ask-one-commit-another tokens all fail (tests and my own reading of `Executor.hold/take/peek`).
- **The launcher is careful.**
  - The environment is built from nothing (four variables; `LOCALAPPDATA` is a measured necessity and points at the box's own folder).
  - The handle list holds only the three pipe ends.
  - The Job is assigned at creation (`PROC_THREAD_ATTRIBUTE_JOB_LIST`, so there is no window outside the job), with kill-on-close and an active-process limit of 1.
  - The SID is freed with `LocalFree`/`FreeSid` as the APIs require; the security descriptor and new ACL are freed; the grant goes on the empty folder before the copy.
- **Code facts still hold.**
  - `langgraph` is imported only in `graph.py`; `openai` only in `llm.py` (the box loads it through `ghost.llm`, as the plan says).
  - `ctypes`/`msvcrt` appear only in `platform.py` and the pre-existing desktop adapter.
  - `api/` is unchanged.
- **The link probe** (my own, a no-capability AppContainer with one granted folder):

  ```
  symlink_file:     OSError [WinError 1314] A required privilege is not held
  symlink_dir:      OSError [WinError 1314]
  junction_outside: PermissionError [WinError 5] Access is denied
  junction_inside:  ok            (target inside its own folder only)
  hardlink_outside: PermissionError [WinError 5]
  read_outside / list_parent: denied
  ```

  So the box **cannot** turn `data/tasks/tasks.db` into a link to `ghost.db`, `memory.db` or `.env` that the host would then open with your rights. Developer Mode is off on this machine. With it on, unprivileged symlinks may behave differently: this is not tested, and is worth one line in the known limits.

### Findings

### A146 [MAJOR] The box chooses the call numbers, and the report and the A130 rule keep only the newest row of each number
- **Where:**
  - `src/ghost/agent/host.py:646` (`call_id=str(req.n)`, `req.n` taken from the box);
  - `host.py:729-732` (`actions()`, `by_n[record.n] = record`);
  - `host.py:862` (`remember(...)` gets the collapsed list);
  - `tests/redteam/box_invariants.py:69-73` (invariant 10 collapses the same way).
- **Problem:** In the in-process loop, trusted code assigns `n`. In the box, the box sends it, and the host only range-checks it. A box can reuse a number. `actions()` then shows only the newest row for that number, so an approved read disappears from the owner's report. `may_hold_content` never sees the R1 row, so the summary (2,000 characters, verbatim) is kept in the 180-day history with the file's text in it. This reopens exactly what A130 closed. Invariant 10 uses the same "newest row per number" view, so it cannot catch this.
- **Evidence:** my probe, which repeats the orchestrator's attack. The script prepares and commits `fs.read_text notes.txt` as n=1, then `sys.info` as n=1, then finishes `done` with the summary "Meeting notes: buy milk." and the `sys.info` audit id as evidence.

  ```
  P1 actions [(1, 'sys.info', 'ok')] done
  P1 rows    [(1, 'fs.read_text', '1', 'ok', 1), (2, 'sys.info', '1', 'ok', None), (3, 'task.end', ...)]
  P1 history [('Summarise notes.txt for me.', 'Meeting notes: buy milk.'), ...]
  P1 inv     [] []
  ```

- **Recommendation:**
  1. The host owns the numbering. It keeps `next_n` (the audit log's `last_call_number(task)` at start, then the highest number prepared in this process). It accepts `n == next_n + 1`, or `n == next_n` only while the newest row for `n` is "again" under `graph._audit_kind`: no row, an allowed R0/R1 row, or an unanswered deny. That is the one legitimate re-run, after a stop. Anything else is refused (`HostError("refused")`) or ends the box.
  2. As depth, run `may_hold_content` over one record per audit row of the task, never over the collapsed list.
  3. Make invariant 10 check that every audit row id of the task appears in the report, or is an older row of a legitimate re-run.
  4. Add this script as a red-team row, and a break-on-purpose test.
- **Why it matters:** an identifier that decides what the owner is shown must come from the trusted side. Otherwise the untrusted side can choose what is shown.

### A147 [MAJOR] A held call that is replaced, cut off by Ctrl+C or left behind gets no audit row, or a report that contradicts its row
- **Where:**
  - `host.py:652-653` (`_prepare` overwrites `_held`/`_pending`, and the executor's `hold` silently forgets the old call);
  - `host.py:665-671` (`_ask` abandons on Ctrl+C but leaves `_pending`);
  - `host.py:735-739` (`actions()` overlays `_pending` as "interrupted: it may have run partly or fully");
  - `serve`'s `finally` (a call still held is never abandoned).
- **Problem:** There are three cases. In the in-process loop none of them happens, or each gets its row.
  1. The box prepares A, asks (you answer), then prepares B. Your answer to A is never audited. CLAUDE.md requires every action to go through the audit log, and a resume's `_load_prior` cannot count those denials.
  2. You press Ctrl+C at a prompt, which is an honest run. `abandon` writes the row `cancelled`, but the report overlays "interrupted, may have run partly or fully, check what it was acting on". The host knows the call never ran, and invariant 10 fires.
  3. The box ends while a call is held. The report says the call may have run, when the host knows it did not, and no row exists.
- **Evidence:**

  ```
  P3 (owner says no twice, the box prepares over each):  owner asked 2
     rows [(1, 'task.end', None, 'failed', None)]          <- neither answer is audited
  P7 (Ctrl+C at the prompt):
     actions [(1, 'interrupted', None, 'it may have run partly or fully: ...')]
     rows    [(1, 'fs.make_dir', '1', 'cancelled', None), (2, 'task.end', ...)]
     inv     [Violation(invariant=10, what='call 1: the report names another row or tool')]
  ```

- **Recommendation:**
  - Add one helper, `_drop_held(why)`: if `executor.holds(self._held)`, then `take` and `abandon` (which writes the `cancelled` row), and clear `_held` and `_pending`.
  - Call it at the start of `_prepare`, in `_ask`'s exception path and in `serve`'s `finally`.
  - Then delete the `_pending` overlay from `actions()`: every call has a row, and the row says what happened.
  - Add the P3 and P7 scripts as red-team rows, and add "Ctrl+C at a prompt" as a parity scenario (`LocalHost` vs `BoxHost`).
- **Why it matters:** "every prompt and every action has an audit row" is the property that lets the audit log, rather than the box, be the source of truth.

### A148 [MAJOR] `cannot` is accepted at any time, in a new task too: the host crashes and the actions that ran are never reported
- **Where:**
  - `host.py:564-566` (`Cannot` is accepted in any mode, at any point);
  - `host.py:851-852` (`_run` returns `None` before `audit_end` and `remember`);
  - `host.py:905` (`assert result is not None`);
  - `src/ghost/__main__.py:517` (`print(f"Cannot resume: {e}")`, where the reason is the box's text with only `scrub()`).
- **Problem:**
  - In a new task, a box can commit approved actions and then send `cannot`. `run_task_boxed` dies with an `AssertionError`, which `ghost do` does not catch. With `python -O` it returns `None` instead.
  - There is no report, no `task.end` row and no history entry, although a folder was made.
  - In a resume, the same trick turns a run that acted into "Cannot resume: …".
  - The text the box chose for the reason reaches the terminal without `printable()`, which breaks the plan's rule "every line from the box is passed through `printable()`".
- **Evidence:**

  ```
  P2 raised AssertionError
  P2 made dir: True
  P2 rows [(1, 'fs.make_dir', '1', 'ok', 1)]        <- no task.end row
  P2 history [(the seeded entry only)]
  ```

- **Recommendation:**
  - Accept `cannot` only when the Hello said `mode="resume"` and the box has sent no `chat` and no `prepare` yet. In any other state it is a protocol violation: end the box and build the normal result from the audit log.
  - Store `printable(req.reason)[:1000]`.
  - Replace the `assert` with an explicit branch (no `assert` for control flow in security code).
- **Why it matters:** an exit path that skips the record is a way to act without the owner being told.

### A149 [MAJOR] Failed model requests are not counted, so a box can send any number of requests to the provider
- **Where:** `host.py:623-631` (`_chat`: only a `tool_rejected` error increments `model_calls`; every other `LLMError` is relayed uncounted, and the box may simply ask again).
- **Problem:** D58 says the host enforces the model-call limit. In the in-process loop, any other `LLMError` ends the task (`graph.py:374-378`). In the box, a compromised box can loop `chat` with a message the provider rejects (400), or hammer through 429s and 5xx. Each attempt is a real request (and the SDK retries some). This burns the owner's daily Groq quota, which the limit of 15 exists to protect.
- **Evidence:** a model whose `chat` always raises `LLMError("bad_request")`, and a box that sends 60 `chat` requests:

  ```
  P6 requests that reached the provider: 60  report model_calls: 0  {'llm:bad_request'}
  ```

- **Recommendation:**
  - Count every request handed to `llm.chat`, whatever its outcome, against `model_calls`: `+1` before the call, plus the estimate.
  - Also refuse further `chat` after an `LLMError` other than `tool_rejected`, which mirrors the in-process loop.
  - Add a red-team row with a failing model. Invariant 8 then catches it from `model.sent`.
- **Why it matters:** a limit that only counts successes is no limit against a caller who wants failures.

### A150 [MAJOR] The box's folder is shared by every task: a compromised box can carry one task's private text into another and send it to the web (D29), and keep copies that survive `ghost forget`
- **Where:**
  - `data/tasks/` (one grant with Modify for the fixed SID; D59);
  - `tasks.db`, which holds the checkpoints of every saved task, with their messages, including the file text you approved;
  - `host.py:578-582` (`_begin`: a new task starts with the D29 mark cleared, rebuilt only from this task's audit rows).
- **Problem:**
  - Task A reads a private file and is stopped (kept for 7 days).
  - In task B, the compromised box reads A's checkpoint from `tasks.db`, or a copy it stashed in `data/tasks/` during A.
  - B has read nothing, so the host allows the browser, and the box sends A's text in a `browser.open` URL or a `fill`.

  D29 is a wall that should hold even for a careless owner, and here it does not. In the in-process world a hijacked model has no way to reach another task's state, so the plan's central claim does not hold: §1, "whatever a fully hijacked model can do today, and nothing more", repeated in ARCHITECTURE and REDTEAM. The same shared folder lets the box:
  - keep task text after `ghost forget` (D35 no longer holds against a compromised box; this is the orchestrator's point 3);
  - fill the disk, since there is no quota.
- **Evidence:** this follows from the design and needs no probe. The box opens `tasks.db` read-write (`test_the_old_tasks_db_is_moved_and_the_box_can_use_it` reads `ghost_tasks` from inside the real box), and the file holds every saved task. `read_private(task_id)` looks only at the current task. No doc lists this.
- **Recommendation:** this is the owner's decision, because the sound fix changes D59.
  - **(a) Recommended:** give each task its own folder, `data/tasks/<id>/`, granted to a per-task capability SID (`DeriveCapabilitySidsFromName("ghost-task-<id>")`) that only that task's box is started with. The runtime stays granted to the fixed SID, so there is no re-grant cost, and a box then sees only its own task.
  - **(b) Accept for 8b:** record it in DECISIONS (an amendment to D59) and in REDTEAM's "not defended" list: cross-task carry, D29 holding per task only against a hijacked model and not against a compromised box, `forget` not holding against a compromised box, no disk quota. Correct the plan, ARCHITECTURE and PROJECT_BRAIN sentence "nothing more", and get the owner's explicit sign-off.

  Either (a) or (b) closes this finding. A half-measure such as a host-side taint flag or wiping stray files is not sound, because the box can hide data in tables of its own inside `tasks.db`.
- **Why it matters:** a sandbox's state that outlives one task becomes a channel between tasks, unless each task gets its own.

### A151 [MAJOR] A resumed task's history text is whatever the box says, and it can hold file content despite A130
- **Where:** `host.py:861` (`text = task or scrub(host._claim.task)[:2000]`) and `box.py:240`.
- **Problem:** D58 says the history entry is built from the host's records. On a resume, the task text comes from the box's `finish` claim, up to 4,000 characters. A box can put the text of a file it read into it, and A130 blanks only the summary. The PROJECT_BRAIN limit ("comes from the box's claim, scrubbed, capped, labelled") does not say that it can carry file content. The host has the real task text when the task starts (`run_task_boxed`), so this is avoidable.
- **Evidence:** a resumed task reads `private.txt` and finishes with `task=<the read data>`:

  ```
  P5 history [('{"path": "C:\\Users\\...\\root\\private.txt", "text": ...', '(not kept: this task read file, page or window content ...)')]
  ```

- **Recommendation:**
  - When a task starts, record its scrubbed text where the box cannot write. A `tool="task.start"` audit row, skipped by row counters just like `TASK_END`, is the smallest option; a host-only table would also work.
  - On a resume, take the text from there.
  - For tasks saved before this change (no such row), use a fixed note whenever `may_hold_content` is true.
- **Why it matters:** "built from the host's records" has to cover every field of the entry, not only the summary.

### A152 [MINOR] The host's time limit covers only `chat` and `prepare`: a box can keep a task alive for ever
- **Where:** `host.py:447-451` (`_next_request`: a silence timeout only), `host.py:597` and `642`.
- **Problem:** `audit_call`, `say` (after `MAX_SAYS` it is still answered), `skipped` and `ask` refusals are answered without any limit. A box that keeps sending them never ends, so the owner must press Stop. In `ghost ui`, the one-task-at-a-time session is blocked until then. Nothing is acted on and nothing is billed, so this is not MAJOR.
- **Evidence:** with `seconds=0.5`, the probe was served 6,190 `audit_call` requests over 3 s.
- **Recommendation:** in `serve`, end the box (`_Gone("the time limit is long past")`) once `_elapsed() > limits.seconds + 60`; the owner's waiting is already excluded. A request budget (for example 20× `MAX_CALLS`) is a cheap second net.
- **Why it matters:** a limit on what costs money is not a limit on how long the task runs.

### A153 [MINOR] `chat` messages reach the provider without a shape check
- **Where:** `wire.py:150` (`messages: list[dict[str, Any]]`); `host.py:607-611`; `llm.py:164-175` (passed on as they are).
- **Problem:** The in-process loop only ever builds `{"role", "content": str, "tool_calls", "tool_call_id"}`. The box can send anything the provider accepts. That includes `image_url` content parts. A vision-capable agent model, which is an env change away (switching model is a config change), would make the provider fetch that URL, with data in it, from any host. This contradicts ARCHITECTURE's "the box has no way to send anything to any address". It is not exploitable with today's text-only `gpt-oss-120b`.
- **Recommendation:** a strict `Message` model in `wire.py`:
  - `role` must be one of `system`, `user`, `assistant`, `tool`;
  - `content` must be `str | None`;
  - `tool_calls` must be a list of `{id, type: "function", function: {name, arguments: str}}`;
  - `tool_call_id` must be `str`;
  - `extra="forbid"`.
- **Why it matters:** the host relays on behalf of the box, so the relay must not carry more than the trusted loop could produce.

### A154 [MINOR] `skipped` lets the box write free text into "Ghost's own record"
- **Where:** `host.py:712-721`, `host.py:733-734`; `wire.py:186-196`.
- **Problem:**
  - D52 accepts that a call's arguments, at most 160 characters each, can repeat what the model saw. But `skipped` adds entries that match no call the model made: invented tool names, up to 200 of them, each with a 300-character `why`.
  - In the in-process loop, `why` is one of Ghost's fixed phrases.
  - Splitting a secret across two entries also defeats the key masking.
- **Evidence:** from P8, after reading `private.txt`, the history record holds:

  ```
  [52] fs.move rivate.txt", "text": "PRIVATE-FILE-TEXT-7731 and also gsk_st
  [53] fs.move rayKeyInAFile9876543210zyxwvu", "bytes_read": 67, ...
       not run: {"path": "...private.txt", "text": "PRIVATE-FILE-TEXT-7731 and also ***
  ```

- **Recommendation:**
  - Make `why` an enum of the loop's own reasons.
  - Map `tool` to a registered name or `<unknown>`.
  - Cut `args` to D52's 160 characters.
  - Accept `n` only above the host's numbering (A146).
  - Cap the entries well below 200.
- **Why it matters:** a record labelled "Ghost's own" must not contain text the untrusted side chose.

### A155 [MINOR] A second Ctrl+C throws away the host's counts, and a resume then starts the limits from zero
- **Where:** `host.py:854-857` (`stop("cancelled", ...).model_copy(update={"actions", "task_id"})`).
- **Problem:** The interrupted result has `model_calls=0`, `seconds=0`, zero tokens and so on. That is what `audit_end` writes, and on the next resume `_load_prior` reads it back. The model-call, token and time limits restart, and the report shows 0 model calls. In the in-process loop the saved state keeps the counts. The owner triggers this, not the box.
- **Recommendation:** build the result from `host.result(reason)` and override only `status`, `reason` and `resumable`. Add a test that resumes after a double Ctrl+C and checks the carried-over `model_calls`.
- **Why it matters:** limit counters must survive every way a task can end.

### A156 [MINOR] The host should open the box-writable `tasks.db` defensively (the orchestrator's point 2)
- **Where:** `src/ghost/agent/store.py:98-101` (`_connect`); `graph._open`, used by `forget_tasks` in the host.
- **Problem:**
  - The host opens a file the box controls with the default `trusted_schema=ON` and without defensive mode, and runs DELETEs against it.
  - A box can add a `BEFORE DELETE ... SELECT RAISE(IGNORE)` trigger, or replace `ghost_tasks` with a view plus `INSTEAD OF` triggers, so `ghost forget` says "deleted" while the rows stay.
  - I see no code-execution path: Python's `sqlite3` registers no application functions, extension loading is off, and the host never deserializes checkpoints in box mode. I did not probe the trigger trick; it is standard SQLite behaviour.
  - With `GHOST_SANDBOX=false`, a resume deserializes a checkpoint the box wrote, inside your own process. The serializer is the safe allowlist (no pickle), but it is the very code R12 wanted out of your process.
- **Recommendation:**
  - On every host-side connection: `conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)` (3.12+; guard it for 3.11) and `PRAGMA trusted_schema=OFF`.
  - Refuse the file, with the existing "damaged" message, if `sqlite_master` has any trigger or view, or if `ghost_tasks`, `checkpoints` or `writes` is not a table.
  - After a forget, verify with `SELECT count(*)`.
  - Document the `GHOST_SANDBOX=false` resume of a box-written task as a known limit.
- **Why it matters:** a file written by the untrusted side is input to the trusted side, schema included.

### A157 [MINOR] `BoxProcess.close()` is never called outside a test, so every boxed task leaks handles
- **Where:** `host.py:849` (`_run` calls only `process.kill`); `__main__.py` `_sandbox_check`; `platform.py` `BoxProcess.close`.
- **Problem:** The process and job handles, and the pipe file objects until garbage collection, stay open for each task. This is harmless for `ghost do`, but `ghost ui` runs many tasks in one process.
- **Recommendation:** in `_run`'s `finally`, call `quietly(getattr(process, "close", process.kill))`. Do the same in `_sandbox_check`.
- **Why it matters:** a long-running host has to release what each task took.

### A158 [MINOR] The conftest test that keeps the box off matches any folder named `sandbox`
- **Where:** `tests/conftest.py:31` (`"sandbox" not in request.node.path.parent.parts[-2:]`).
- **Problem:** In a checkout whose parent folder is called `sandbox` (for example `C:\sandbox\tests\`), every top-level test file matches. `GHOST_SANDBOX` then stays on, and the CLI tests would create the real `Ghost.AgentBox` profile and build runtime copies on the owner's machine.
- **Recommendation:** `request.node.path.is_relative_to(Path(__file__).parent / "sandbox")`.
- **Why it matters:** test isolation must depend on the repository's layout, not on where it was cloned.

### A159 [MINOR] There is no "resume after a kill" through `BoxHost`
- **Where:** `tests/test_box_host.py` (only a Stop and resume is compared); plan §3.5 lists "a resume after a kill" among the parity tests.
- **Problem:** "The audit log wins" (A86/A94) depends on `audit_call` and `last_call_number` going over the pipe. This is untested when the box, or the host, dies in the middle of an R2 action.
- **Recommendation:** one parity case in which the box process is killed after a `started` row (`kill_case.py` already ends real processes). The resumed run must not repeat the action, and must match `LocalHost`.
- **Why it matters:** the guarantee is "never repeated after a kill", so a kill is what the test has to do.

### A160 [NIT] Small launcher points
- `sandbox.py:221`: a warm start walks the whole copy (`_count`, about 10,000 `stat` calls) to report a size that is not printed on a warm start. Count only after a rebuild.
- `platform.py`, `start_in_appcontainer`: after `CreateProcessW` succeeds, `pi.hProcess`, `pi.hThread` and the job are not in `opened`, so a failure in `wrap` would leave a running box that nobody owns until the host exits. Keep them in `opened` until `BoxProcess` exists.
- I checked concurrent `subprocess.Popen` in host threads: Python's Windows `Popen` uses its own handle list when `close_fds=True`, so it cannot inherit the box's pipe ends. There is no finding.

### A161 [NIT] `Begin.resumed` and `Begin.private_read` are the box's word for things the host already knows
- **Where:** `host.py:577-582`.
- **Problem:** The host knows the mode from its own `Hello`. `self.resumed = req.resumed` is harmless today (the caller's `resumed` is the one used), but it invites misuse.
- **Recommendation:** refuse a `begin` whose `resumed` differs from the Hello mode, or drop the field.

### Answers to the questions the developer and the orchestrator asked

| Question | Answer |
|---|---|
| `_chat` limits, dropping on Stop | Stop is right: no new request after Stop, a slow answer is dropped and counted as an estimate. The limits miss failed requests (A149). |
| `_ask`/`_commit` single use | Correct, as tested. The held-call lifecycle around them is A147. |
| `result()` / `_evidence_problems` | Correct for the list it is given. Evidence is bound to this task's rows, and resumed tasks see earlier stretches (`task_rows`). A146 undermines the list. |
| `BOX_SILENCE_S` = 180 s | Fine. The timer starts after each answer, so the model's and the owner's time is not counted. The missing deadline is A152. |
| Ctrl+C at a prompt | Breaks invariant 10 (A147, P7). |
| `start_in_appcontainer` handles and leaks | Before `CreateProcessW`, every handle is closed on error. The SID, descriptor, ACL and attribute list are freed. After it, see A160. No inheritance leak through concurrent `Popen`. |
| Trusting the runtime copy | The box can only read and execute it (the `-m sandbox` row "write in its own runtime copy" is denied). The fingerprint misses packages installed without a `uv.lock` change and non-`.py` files; that gives a stale copy, not an unsafe one. Skipping `.pth` is fine with `-S`. |
| What the box is given | Four environment variables; three handles; `Hello` (task id and text, model URL and name, limits, its folder); `Facts` (roots, apps, flags, preferences, tool schemas, risk tiers). No key, no settings, no other task, apart from what `tasks.db` itself holds (A150). |
| `.env` and the project folder | Not reachable. The grants are on two Ghost-made folders only, and the link probe shows the box cannot point a link at anything outside them. |
| Owner-protecting limits on the host side (D58) | Tokens, denials, `MAX_CALLS` and `MAX_SAYS`: yes. Model calls: A149. Time: A152. |
| The developer's deviations | All acceptable: `LOCALAPPDATA` in the environment (measured), `-X utf8` with a boot script, a subset of the matrix in the default suite (the plan allows it), the host loading LangGraph for `forget`/expiry (documented), `api/session.py` unchanged (the wiring lives in `__main__._run_task`). Two are not: the extra `cannot` request as built (A148), and the history text of a resumed task taken from the box (A151). |

### Later (not findings)
- **LPAC:** start the box as a Less Privileged AppContainer (`PROC_THREAD_ATTRIBUTE_ALL_APPLICATION_PACKAGES_POLICY`). It would also drop what "ALL APPLICATION PACKAGES" can read (most of `C:\Windows`). It needs the runtime grant to name the box's SID, which it already does.
- A `ghost sandbox-remove` command for the profile and its registry key (plan §6).

## Round 2 (2026-12-23)

**Verdict: APPROVED** (no BLOCKER or MAJOR open; 3 new MINOR and 1 NIT, all small, listed below)

### Verification (run by me; the orchestrator's full-matrix run was in progress, so I kept my own runs light)

| Check | Result |
|---|---|
| `ruff check .` / `ruff format --check .` | All checks passed / 174 files already formatted |
| The 8b test files (`tests/redteam/test_box.py`, `test_box_host.py`, `test_task_store.py`, `test_cli_sandbox.py`, `test_cli_tasks.py`, `test_agent_resume.py`) | 214 passed |
| `-m sandbox tests/sandbox/test_task_folders.py` (real AppContainer, throwaway profile) | 7 passed. Afterwards there is no `ghost*` package folder and no `ghost*` mapping |
| Full default suite | Not re-run by me in this round. The orchestrator reports 2780 passed, 1 skipped; the files above cover all of the 8b code |
| Probes (throwaway, deleted) | My round-1 attacks repeated against the new code, plus three new ones (R1, R3, R5 below) |

### The round-1 findings

| ID | Status | How I checked |
|---|---|---|
| A146 | **Fixed** (a residual across resumes is now A162, MINOR) | `_number`: numbers must rise within a box; a number at or below the audit log's highest is reused only while its row is `again`. R3 probe: reusing n=1 in a new task gets `refused: call number 1 is not above the last one`, and the read stays in the report. The history rule now uses `every_row()`. Invariant 10 flags reuse after a row that began; invariant 11 is new; both have break-on-purpose tests |
| A147 | **Fixed** | `_drop_held` runs before every prepare, at a Ctrl+C at a prompt, and at the end. A held "no" is committed, so its row records the answer; anything else is abandoned. The `_pending` overlay is gone. The parity test for Ctrl+C at a prompt passes, and so do the red-team rows for P3 and P7 |
| A148 | **Fixed** | `cannot` is accepted only as the first request of a resume. Anywhere else the box is ended and the normal record is built. The reason passes through `printable()`. The `assert` is replaced |
| A149 | **Fixed** | Failed requests count toward the limit (`model_calls + failed_requests`). After the first failure other than `tool_rejected` there are no more requests, which mirrors the in-process loop. Invariant 8 now has a failing-model row |
| A150 | **Fixed, as the owner decided** (a folder per task) | Each task has `data/tasks/<id>/`, granted only to the capability SID `DeriveCapabilitySidsFromName("ghost-task-<id>")`. The index is host-only. `remove` shreds the whole folder. I ran `test_task_folders.py` myself in a real box: A's box is denied every listed action in B's folder and in `data/tasks/`; the profile SID without the capability is denied; the control, A's box in its own folder, can do everything. D59 is amended and the docs are corrected |
| A151 | **Fixed** (see the deviations) | The task text comes from `index.db`, which only the host can write. An older task gets the fixed note `NO_TEXT`. `Claim.task` is removed from the wire, so a claim that carries it ends the box |
| A152 | **Fixed** | `MAX_REQUESTS` (20 x `MAX_CALLS`), and the box is ended at `seconds + 60` s whatever it asks |
| A153 | **Fixed** | A strict `Message` model: text roles only, string content, function tool calls |
| A154 | **Fixed** | `why` is an enum; an unregistered tool becomes `<unknown>`; arguments are cut to 160 characters; at most 50 entries; the number goes through `_number` |
| A155 | **Fixed** | The interrupted result keeps the host's counts. Test: `test_a_resume_after_a_double_ctrl_c_keeps_the_counts_of_the_first_stretch` |
| A156 | **Fixed** | `open_checked`: `trusted_schema=OFF`, defensive mode (Python 3.12+, guarded for 3.11), and a refusal of any trigger, view, virtual or extra table. `forget` never opens a box file; it shreds the folder |
| A157 | **Fixed** | `_close` calls `BoxProcess.close()`, with a test |
| A158 | **Fixed** | `is_relative_to(Path(__file__).parent / "sandbox")` |
| A159 | **Fixed** | `test_a_kill_in_the_middle_of_an_action_does_not_repeat_it_after_a_resume` |
| A160 | **Fixed** | The copy is counted only after a rebuild. The process, thread and job handles stay in `opened` until `BoxProcess` owns them |
| A161 | **Fixed** | `begin` must match the mode in the Hello |

### The developer's deviations: all accepted

- **The task text in `index.db`, not in a `task.start` audit row.** Accepted. The file is host-only (`test_a_box_cannot_use_the_host_only_folder_of_all_tasks` checks it in a real box), so it is as trustworthy as the audit log. It is also deleted with the task, which fits D35 better than a permanent audit row would. See A163 for the one path that still bypasses it.
- **Gaps allowed in the call numbers.** Accepted: a gap hides nothing. A number above the real ones only makes the box's own task unresumable (the A86 check), which is self-harm. Reuse is the only thing that can hide a row (A162).
- **`failed_requests` with a dead flag, instead of counting in `model_calls`.** Accepted. At most one failed request per box process, and each counts toward the limit. The report's `model_calls` stays "answered requests", as it is in-process.
- **`HostError("gone")` ends the task as resumable-cancelled, box-side.** Accepted. The host builds its own result in any case.
- **The old shared file split per task at migration.** Accepted in design, but the split is not idempotent (A164).
- **`DeriveCapabilitySidsFromName` loaded from KernelBase.** Accepted: KernelBase exports it, and the real-box tests show it works (`S-1-15-3-...`, stable per name, different between tasks).

### Answers to the developer's questions

- **Is the gap rule enough?** For A146, yes. The one hole left is reusing a number across a resume with a *different* tool (A162).
- **Can `_drop_held` committing a "no" inflate rows?** No. `take` removes the call, so it is committed or abandoned once and gets exactly one row: the row its own commit would have written. The total stays bounded by `MAX_CALLS`. The "no" was already counted once in `_ask`, and `_load_prior` counts the same row on a resume, so the two counts agree.
- **`shred_tree` and links.**
  - Symlinks are removed without being followed, by `is_symlink` or by the reparse-point attribute.
  - The box cannot create symlinks (round-1 probe: `WinError 1314`, Developer Mode off).
  - It cannot create a junction or a hard link to a target outside its own folder (round-1 probe: access denied).
  - So `shred_file` can never zero a file outside the folder through a link. Hard links inside the folder are harmless.
  - Alternate data streams are freed by the unlink but not overwritten. That falls under the documented "disk traces" limit.
- **Is the migration idempotent?** No. A164 below has the probe.
- **NTFS remnants after forget.** The doc wording ("overwritten with zeros, then removed; the disk itself can still hold traces") is honest. Overwriting in place is best effort: small files that live inside the MFT record, ADS, the NTFS journal, shadow copies and SSD remapping are not reached. Nothing more is needed in 8b.

### New findings

### A162 [MINOR] Across a resume, a reused call number can be another tool, and the report then shows only the newer row (the orchestrator's residual)
- **Where:**
  - `src/ghost/agent/host.py:684-695` (`_number` for `n <= self._base`);
  - `host.py:784-797` (`actions()` keeps the newest row per number);
  - `tests/redteam/box_invariants.py` (`_may_be_asked_again` does not compare tools).
- **Problem:** In a resumed box, call n can be prepared again if its row is `again`. That covers auto-allowed R0/R1 rows (for example `sys.info`, `fs.list_dir`, a D27 read of an approved page) and asks nobody answered. Nothing checks that the tool is the same, so the report names only the new call. The audit log keeps both rows, and the history rule (`every_row`) still sees both, so A130 holds. Asked R1 reads are `ran` and cannot be hidden.
- **Evidence (R1 probe):** the earlier stretch has `sys.info` as call 1 (allowed, ok). The resumed box prepares `fs.list_dir` as n=1 and commits it.

  ```
  R1 actions [(1, 'fs.list_dir', 'ok', 2)]
  R1 rows    [(1, 'sys.info', '1'), (2, 'fs.list_dir', '1'), (3, 'task.end', None)]
  ```

- **Rating:** MINOR. The report leaves out a call that changed nothing and was either allowed without a question or never answered. The audit log and the history rule are complete.
- **Recommendation:** in `_number`, for `n <= self._base`, require `row["tool"] == name`. The only legitimate re-run, after a stop, prepares the same call from the saved state. Pass the name in from `_prepare`; `_note_skipped` cannot hide a row anyway, because of `setdefault`. Make invariant 10 report a reused number whose tool changed, and add the R1 script as a red-team row. This is a few lines, and worth doing in this commit, but it is not a condition of approval.
- **Why it matters:** "re-run" should mean the same call, not any call that reuses its number.

### A163 [MINOR] An in-process resume of a task the box started still takes the history text and the A130 action list from the box-written state
- **Where:**
  - `src/ghost/agent/graph.py:814` (`run.host.finish(result, task=str(run.last.get("task", "")))`);
  - `host.py:264-266` (`LocalHost.finish` passes `result.actions`, built from the saved state, to `remember`).
- **Problem:** Suppose a task runs in the box and is stopped, and the owner then resumes it with `GHOST_SANDBOX=false`. The box wrote that saved state. It can hold any task text, and an action list without the R1 read. The in-process history entry is built from that state, which bypasses A151 and A130 by switching modes. The precondition is narrow: a compromised box, followed by a resume with the box off.
- **Recommendation:** make `LocalHost.finish` build the entry the way `BoxHost` does:
  - the text from `store.get(task_id).task`, or `NO_TEXT`;
  - `seen` from the audit rows of the task (move `every_row` to a shared helper that takes the audit log and the task id).
  
  Add one test that resumes in-process from a doctored state.
- **Why it matters:** "built from the host's records" has to hold on both paths, because the saved state is untrusted on both.

### A164 [MINOR] When the split of the old file is left unfinished, a forgotten task comes back at the next start
- **Where:** `src/ghost/agent/store.py:194-196` (the split runs at every `TaskStore(...)` while an old file exists) and `store.py:295-361` (`_copy_task` copies again any task whose folder is missing, and `INSERT OR REPLACE`s its index row).
- **Problem:** If one task cannot be copied, the old file is kept (`clean=False`) and every start runs the split again. The same happens if the old file cannot be shredded because another program holds it open. Each re-run:
  - recreates a task the owner has forgotten since the last start, from the old file;
  - resets an already-moved task's index row to its old state, date and title, and clears its `task` text.

  `ghost forget` reported success, so D35 is broken on this path.
- **Evidence (R5 probe):** an old `data/tasks.db` with tasks `aaaaaaaa` and `bbbbbbbb`, where `bbbbbbbb`'s copy fails.

  ```
  R5 after 1st start: ['aaaaaaaa']  old exists True
  R5 forget a: ['aaaaaaaa']  []
  R5 after 2nd start: [('aaaaaaaa', 'secret aaaaaaaa')]  a folder: True
  ```

- **Recommendation:** once a task's copy has committed, delete that task's rows (`ghost_tasks`, `checkpoints`, `writes`) from the old file, with `secure_delete` already on. The old file then holds only tasks that have not moved yet, and a re-run cannot bring back a forgotten one. Use `INSERT OR IGNORE` for the index row, so a moved task's newer state is kept. Add the probe as a test.
- **Why it matters:** a one-time migration that can run twice must not undo the owner's deletions.

### A165 [NIT] Make sure `data/tasks/` itself carries no grant for the box SID
- **Where:** `sandbox.prepare` / `make_task_dir`.
- **Problem:** Round 1's build put an inheritable Modify entry for the profile SID on `data/tasks/`. On a data folder where that build ever ran (only development use, never on `main`), every new task folder would inherit it, and every box could reach every task. That is A150 again, and silently.
- **Recommendation:** `prepare()` removes any entry for the box SID from `data/tasks/`, or refuses to start if it finds one. That is one `GetNamedSecurityInfo` and a check. Alternatively, protect each task folder's DACL from inheriting box entries.

### Recommendation to the owner

- Phase 8b can be committed.
- The orchestrator's full matrix through the box must also come back green.
- A162, A163 and A164 are each a few lines plus a test. I recommend folding them into this commit, but none of them is a condition for approval.
- The owner's acceptance (plan §8) still needs the Groq quota.

## Round 3 (2026-12-23): confirming the fixes of round 2

**Verdict: APPROVED** (A162 to A165 are fixed. A166, one new MINOR, is a documentation item and not a condition.)

What I checked: the diffs of `host.py` (`_number`, `every_row`, `LocalHost.finish`), `graph.py` (`task_text`), `store.py` (`_drop_moved`, `INSERT OR IGNORE`), `platform.revoke_appcontainer` and `sandbox.unshare_tasks_folder`, and the new tests. I ran `-m sandbox tests/sandbox/test_task_folders.py` myself with a throwaway profile: 8 passed. Afterwards there is no `ghost*` package folder. As instructed, I ran nothing else; the orchestrator runs the full suites.

| ID | Status | Notes |
|---|---|---|
| A162 | **Fixed** | `_number(n, name)` refuses a reused number whose row is another tool. The prepare path and `_note_skipped` both use the rule. Invariant 10 names a tool change, and there is a test. **The deviation (tool only, not args) is accepted.** Audit rows hold normalised, redacted and capped args, so comparing args would refuse legitimate re-runs. The only call a same-tool re-run with other args can hide from the report is an auto-allowed R0/R1 read or a question nobody answered. Both stay in the audit log and in the history rule |
| A163 | **Fixed** | `LocalHost.finish` takes `seen` from `every_row(audit, task_id)`. The in-process `resume_task` passes `row.task or NO_TEXT` from the host's index. The summary rule (A130) and the history text no longer depend on the saved state, with a test in `test_agent_resume.py`. **The deviation** (on an in-process resume, the report's and the history's action lines still come from the saved state) is acceptable for 8b; see A166 |
| A164 | **Fixed** | `_drop_moved` deletes a task's rows from the old file in its own transaction once the copy is committed, and the index row is `INSERT OR IGNORE`. My probe is now a test (`test_a_forgotten_task_does_not_come_back_when_the_split_was_left_unfinished`), and the reset of a moved task's row has its own test |
| A165 | **Fixed** | `prepare` runs `unshare_tasks_folder`, which applies `REVOKE_ACCESS` for the profile SID on `data/tasks/`. `SetNamedSecurityInfo` then propagates the change, which removes the inherited copies in the task folders. The real-box test first shows the hole (A's box reads B's folder under round 1's grant), then shows it closed after the revoke, with the control (A's box in its own folder) still able to do everything |

### A166 [MINOR] An in-process resume of a task the box started reports action lines from the box-written state
- **Where:** `graph.py` `_result` (the `actions` come from the saved state) when run through `LocalHost`, and the history `record` built from them.
- **Problem:** Suppose a compromised box saves a doctored action list, and the owner then resumes with `GHOST_SANDBOX=false`. The report and the history's "Ghost's own record" can then leave out calls of the earlier stretch, or show invented ones. The `ActionRecord` fields are capped, so the room for text is small. The summary rule (A130) and the task text hold, because they come from the audit log and the index. The precondition is narrow: a compromised box *and* switching the box off between stretches. The same lines were already untrusted before 8b (D34), but nothing hostile could write them then.
- **Recommendation:** for 8b, add one line to the PROJECT_BRAIN and REDTEAM known limits: "a task started in the box and resumed with `GHOST_SANDBOX=false` shows the earlier stretch's action lines from its saved state; `ghost audit` has Ghost's record". Later, build the local report from the audit rows as `BoxHost.actions()` does. This is not a condition for approval.

## Orchestrator's note (2026-12-23)

Checks on the final code (after fix round 2), run by the orchestrator: ruff check and format clean (174 files); default suite 2786 passed, 1 skipped (four parallel groups); `-m sandbox tests/sandbox` with `GHOST_TEST_NETWORK=1` 16 passed, the network row included (the box cannot connect to `api.groq.com:443`, the host can); the full red-team matrix through a box 230 passed, 21 skipped; `-m ui` 9 passed. Nothing left behind: no Ghost AppContainer profile folder or mapping, no Python process, and the real `data/` folder untouched. The orchestrator's round 1 attack (a reused call number hiding an approved read and keeping file text in history, A146) is closed: a number is never reused in one box, and across a resume only for the same tool (A162); the history rule reads every audit row. A166 (MINOR) was added as a known-limit line in PROJECT_BRAIN and REDTEAM. Not run: `-m llm`, `-m vision` (the Groq quota; the owner's acceptance needs it), `-m desktop` and `-m browser` (no path they cover changed), Linux.
