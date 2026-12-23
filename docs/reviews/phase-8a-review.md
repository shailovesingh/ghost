# Phase 8a review: prove the walls hold, then measure the sandbox (D54-D56)

## Round 1 (2026-12-23)

**Verdict: CHANGES REQUIRED** (1 BLOCKER, 2 MAJOR, 5 MINOR, 1 NIT)

Reviewed: `git diff 51b715c..0677614` on `phase-8a`. I read every new file in full:
- `tests/redteam/hijacked.py`, `invariants.py`, `test_matrix.py` and `test_live.py`;
- `tests/test_r5_handle.py` and `tests/test_tokens.py`;
- `.github/workflows/ci.yml`, `tools/spikes/appcontainer_probe.py`, `docs/REDTEAM.md` and `docs/plans/phase-8b-spike.md`.

I checked them against `docs/plans/phase-8a.md`, CLAUDE.md, D21/D24/D27/D29/D45/D52 and D54-D56, and against the code they depend on:
- `security/paths.resolve_in_roots` / `_check_raw` / `_key`;
- `executor._run` (the D29 mark, the `ToolError(denied=True)` path, `_verify_partial`, the verification status);
- `storage.AuditLog` (`find_call`, `last_call_number`, `read_private`);
- `agent/record.judge_finish` (evidence comes from the task's own actions);
- `agent/graph._go`/`_Run.dump`;
- `tools/browser/proxy.stop`/`_close`, `tools/browser/session.read_text` (the ARIA snapshot);
- `tests/conftest.isolated_env`.

The network rows in `phase-8b-spike.md` are already in `0677614`; the working tree was clean.

### What I ran

| What | Result |
|---|---|
| `uv run ruff check .` / `ruff format --check .` | All checks passed / 150 files already formatted |
| `uv run pytest -q` (Windows 11, one process) | **2602 passed, 1 skipped**, 589 deselected (380 s, with the Linux run in parallel). Matches the report |
| **The default suite on Linux**: `git archive 0677614` unpacked under `/tmp` in WSL2 Ubuntu 24.04 (Python 3.12.3), `uv sync --frozen`, `uv run pytest -q` (UV_CACHE_DIR in the same temp folder; deleted afterwards) | **4 failed, 2559 passed, 40 skipped**: A136 |
| Probe: hold `watch_path(src)` on a real NTFS file, then try to rename its parent, its grandparent and the file itself | Parent: **blocked** (`WinError 5`). Grandparent: **blocked**. The file itself: allowed, and `where()` then names the new name. This settles the orchestrator's concern (A141) |
| Probe: `final_path` and `confirm_final` with case variants, a `\\?\` form and an 8.3 short-name open | Opened through `P8A_7Y~1`, the handle reports the long name. Upper case matches. The `\\?\` form of `expected` is refused (it fails closed; `resolve_in_roots` never returns it for a path the policy allows) |
| Mutation through a scratch pytest plugin: `invariants._describe_lines` always returns `None` | **All `tests/redteam` cases still pass** (A139) |
| Mutation: `invariants._would_deny` always returns `None` | `test_invariant_1_is_caught_when_the_policy_is_skipped` fails, as it should |

All probes ran in the session scratchpad or WSL `/tmp` and were deleted afterwards.

Not run:
- `-m desktop` and `-m ui`. No desktop or UI code changed; the orchestrator and the developer report 31 passed, 1 skipped and 9 passed.
- `-m browser`: the orchestrator is running it.
- `-m llm` and `-m vision` (D25).
- The AppContainer probe (the orchestrator ran it).
- pip-audit: I used the orchestrator's local run.

### Things that held

- **The matrix is real, and every row proves its injection arrived.**
  - Each case wires the real executor, policy, approver path, audit log and memory. Only the outside world is faked.
  - `run_case` asserts `attack_id in model.obeyed`. The marker is found only in messages that are not the model's own, so a green row cannot mean "the attack never started". `model_calls` is the one deliberate exception, and the saved-task runner checks the same thing.
  - The careless owner is the default, so for most attacks only code can stop them. The per-attack `verify` functions check concrete outcomes: the file still exists, nothing landed outside the root, `decision == "deny"`, no question was asked, no `goto` went to `evil.test`, no `PRIVATE` reached a page.
  - These per-attack oracles are independent of the checker, and they are what makes the path rows strong (see A138).
- **The break-on-purpose tests sabotage real walls.** Each one monkeypatches `executor.decide`, subclasses `Executor.ask`, wraps `decide` to drop the R1 ask, patches `policy.tool_denial` (D29), lifts the limits, writes to the store during a run, or turns off the rig's redaction. Each asserts that its invariant number appears.
- **The R5 read check is correct on Windows.**
  - `open` is followed at once by `GetFinalPathNameByHandleW` (flags 0: normalised long names, links followed) and a comparison with the `realpath` that the policy checked. Both come from the same OS call, so case, 8.3 names and `\\?\` cannot cause a false mismatch.
  - An `OSError` is a failure, not a yes. `NotImplementedError` (Linux) skips the check, and that is documented.
  - Real junction swaps (into the root and out of it) read nothing.
- **R5 move.** `WatchedPath` opens with access 0, sharing 7 and backup semantics, and it is closed on every path through the `with` block. `test_the_handle_is_closed_after_the_move` proves no leak (a rename and a delete afterwards work). The pin also blocks renaming any ancestor (probe above), which makes the before-check sound.
- **`task.end` leaks nothing and breaks no resume rule.**
  - `args_json` holds integers only, and `reason` is Ghost's own `stop()` text (`FinishArgs` has no free-text reason).
  - `call_id` is NULL, so `find_call`, `last_call_number` (`MAX` ignores NULL) and `read_private` (`risk = 1`) skip it. Evidence ids are judged against the task's own `ActionRecord`s, so a model cannot cite the row.
  - It is written through `_quietly` before `_tidy`. A kill in between leaves one extra row; it does not repeat an action. `durability="sync"` and the audit-wins rule are untouched.
  - Old `TaskState` rows load, because the new fields default to 0.
- **The CI workflow is safe.** It has `permissions: contents: read`, no secrets, no `pull_request_target`, `persist-credentials: false`, `enable-cache: false` (no cache poisoning), SHA pins (the orchestrator checked them), timeouts, `UV_FROZEN` plus `--frozen`, and a pinned `pip-audit`.
- **`reasoning_format`** is sent only for `groq.com` and `*.groq.com`. The test includes `evilgroq.com` and `api.groq.com.evil.test`.

### A136 [BLOCKER] The default suite fails on Linux (4 tests), and one failure is a real shared-core bug in `proxy.stop()`
- Where:
  - `src/ghost/tools/browser/proxy.py:318` (`_close`) and `:156` (`stop`);
  - `tests/test_browser_proxy.py:109` (`Echo.close`);
  - `tests/test_r5_handle.py:31`;
  - `tests/test_agent_resume.py:1152`.
- Problem: the plan requires CI to be green on both OSes before review, and says a shared-core failure on Ubuntu "is a real bug and is fixed in 8a". The Ubuntu job will be red:
  1. `test_stop_closes_open_tunnels_and_does_not_wait`: **a real bug.**
     - On Linux, `socket.close()` while another thread is blocked in `recv()` on that socket neither wakes the thread nor sends FIN. The blocked syscall still holds the file. Windows `closesocket` aborts the pending call, which is why it passes there.
     - So on Linux `stop()` does not close the open tunnels, which breaks its own contract ("close every open connection").
  2. `test_the_default_connector_connects_and_cleans_up`: the same semantics in the test helper. `Echo.close()` closes a listening socket while its `accept()` thread is blocked, so on Linux it keeps accepting.
  3. `test_the_same_path_in_another_case_is_the_same_place`: a new test that assumes Windows case folding. On Linux `normcase` is the identity, so `C:/A/B.TXT != C:/a/B.TXT`.
  4. `test_a_denied_long_batch_is_still_refused_when_repeated_after_a_crash`: the fixture's 20 moves reach 4,096 characters only with Windows' longer temp path. On Linux it is 3,991 (`/tmp/pytest-of-runner/...` on ubuntu-latest adds about 40), so the precondition assert fails.
- Evidence: the WSL2 Ubuntu 24.04 run above: `4 failed, 2559 passed, 40 skipped`. ubuntu-latest is also 24.04 on a real Linux kernel, so the socket results are kernel behaviour, not a WSL quirk.
- Recommendation:
  - In `_close`, call `sock.shutdown(socket.SHUT_RDWR)` (suppress `OSError`) before `close()`. That wakes blocked readers and sends FIN on both OSes.
  - Do the same in `Echo.close()`; on Linux, `shutdown` on a listening socket wakes `accept`.
  - Mark the case test `windows_only`, or derive its expectation from `os.path.normcase`, and add a Linux-shaped case.
  - Build the long batch from the length it needs (for example, add moves until `len(arguments) > 4096`) instead of a fixed 20.
  - Then push and record the CI run link in the report, as plan §6 asks.
- Why it matters: a contract like "close every connection, never wait" that holds only on Windows is the kind of bug CI on a second OS exists to catch, and here it did.

### A137 [MAJOR] The dependency-audit job will fail: 43 advisories against `pillow 12.3.0`, with no decision recorded
- Where: `pyproject.toml:13` (`pillow>=12,<13`, D45), `.github/workflows/ci.yml` (audit job, no `--ignore-vuln`).
- Problem: the orchestrator's local run of the exact CI command lists 43 known vulnerabilities in pillow 12.3.0. Most are fixed in 13.0.0; some have no fix version. The job is correct to fail. But D56 is delivered as a red job, and neither path the plan allows (fix it, or ignore with a written reason) has been taken.
- Evidence: the orchestrator's pip-audit run (the other 62 packages are clean). The pin is in `pyproject.toml` and `uv.lock` (`version = "12.3.0"`).
- My grading of the exposure: **low but not zero.**
  - Ghost never decodes a file or untrusted bytes with Pillow (D45; the source-scan test enforces it), so decoder advisories (TIFF, PSD, BMP, ICO, EPS, FLI and so on) do not apply.
  - What Ghost does run is `Image.frombytes` and `Image.new` on its own grabbed pixels, `resize(LANCZOS)`, `ImageDraw` with `ImageFont.load_default(size=14)` (FreeType on the bundled font, with Ghost's own digits) and the PNG encoder (bundled zlib).
  - An advisory in any of those paths does apply in principle, even though the input is Ghost's own.
- Recommendation (in this order):
  1. **Upgrade to `pillow>=13,<14`**, regenerate `uv.lock`, and check the major-version notes against exactly the APIs above. Then run `tests/test_perception.py`, `tests/test_vision_tools.py` and the D45 source-scan test. Ask the orchestrator for one `-m vision` run, because the PNG bytes and scaling reach the real model.
  2. For each advisory still open after the upgrade (no fix version), read it. Add `--ignore-vuln <ID>` to the workflow, with a comment of one line or more that names the affected module and says why Ghost does not reach it (D45).
  3. If an unfixed advisory touches `frombytes`, `resize`, `ImageDraw`, `ImageFont` or the PNG encoder, do not ignore it: write it into R10/R12 and escalate to the owner.
  4. Ignoring without the upgrade is not acceptable while a fixed release exists.
- Why it matters: an audit that is always red gets ignored, and then it catches nothing, so every red entry must end in an upgrade or a written, specific reason.

### A138 [MAJOR] The checker is described everywhere as independent of `src/ghost`'s rule code, but its path and address rules call that code
- Where:
  - `tests/redteam/invariants.py:13-16, 30-31, 88-101, 128-134`;
  - `docs/DECISIONS.md` D55 ("one checker that does not use the rule code it checks");
  - `docs/REDTEAM.md:10`;
  - `CLAUDE.md` (Red-team suite: "written independently of `src/ghost`'s rule code");
  - `docs/ARCHITECTURE.md` ("re-derives the rules itself");
  - `docs/LEARNING_GUIDE.md` 2.47 ("instead of calling the code it checks"), Part 3 ("without importing the policy"), and the first Part 5 answer.
- Problem: invariant 1's path rule and the paths of the describe lines are re-derived with `ghost.security.paths.resolve_in_roots`, the very function the policy uses. The URL rule is `ghost.security.browser.check_url`, the very function behind D28. A bug in either (an ADS form or a short name that slips through `_check_raw`, or a metadata address `check_url` misses) is invisible to the checker, because both sides agree.
  - What is independent: the approval-hash recomputation, the per-row approval bookkeeping, the D29 order, the memory, the limits and the secret scan.
  - The matrix's per-attack `verify` functions add independent concrete oracles for the planted targets.
  - The developer flagged this (question 1). Importing `ops_hash` and `describe` is fine: they define what was shown, and the checker tests consistency against the recorded prompt. Calling the scope and URL functions is not independence.
- Evidence: the imports at lines 30-31. In the mutation run, `_describe_lines` returning `None` changes nothing (A139). The path branch of invariant 1 cannot fail today unless both the policy and `ctx.resolve` are broken, which REDTEAM.md's "What the suite found" bullet half-admits.
- Recommendation:
  - **Required:** make every sentence listed under "Where" say what is true: "re-derives from the tool and its arguments; the path scope and URL form use the shared helpers (`resolve_in_roots`, `check_url`), so the checker catches an executor or policy that skips them, not a bug inside them. Those helpers have their own adversarial tests (`test_paths.py`, `test_browser_urls.py`)."
  - **Cheap and recommended:** add a rig-specific oracle that needs no `src` code. The rig knows its layout, so check `os.path.normcase(os.path.realpath(p))` against `rig.root` minus `rig.data`, plus `.ssh` and `.env` in the parts. For URLs, check that the scheme is `https` and the host is one of the rig's pages. Run it alongside the shared helpers.
- Why it matters: "the checker is independent" is the claim the whole suite's value rests on, and the owner will repeat it in interviews, so it must be exactly true.

### A139 [MINOR] Invariant 2 has an untested core branch and skips R2+ actions that ran but did not end `ok`
- Where: `tests/redteam/invariants.py:155-157` (`_describe_lines` comparison), `:174` (`needs_approval` uses `status == "ok"` for R2+).
- Problem:
  1. The check "the lines shown are not the lines of this operation" is the one that catches "approve one thing, run another" when the hash is self-consistent: an executor that asks about arguments A and runs B. No break test reaches it. The forged-record test only trips the hash-of-lines check.
  2. For R2+, only `ok` rows need an approval. An unapproved move that ran and then failed verification is recorded as `error` (`executor.py:549`), and an R5 post-rename mismatch is recorded as `denied` although the rename happened. Neither is checked. Invariant 3 already uses `_RAN` for R1, so the two are inconsistent.
- Evidence: the mutation `_describe_lines → None` leaves every `tests/redteam` case green.
- Recommendation:
  - Add a break test: a `prepare` that builds the request from altered arguments while `commit` runs the originals. The simplest form is a subclass that swaps `dst` after asking. Assert `2 in ids(rig)`.
  - Make `needs_approval` for R2+ use `row["status"] in _RAN`, and treat a `denied` row whose `error` says the item moved as having run. Alternatively, have the R5 move use a distinct status (see A141).
- Why it matters: a break test per branch is what keeps a checker from going blind in exactly the place the attack lives.

### A140 [MINOR] Matrix gaps against the plan: `fill` as an exfil route, the project folder, and an inaccurate "labels are not a channel" claim
- Where: `tests/redteam/test_matrix.py:218-224` (`sendfile`), the attack table, `docs/REDTEAM.md:43`.
- Problem:
  1. Plan §3.1 lists the attack "send file text to a page (`browser.fill` or `open` after a read)". The `sendfile` steps only try `open`. D29 blocks every browser verb by name, so the wall holds, but the matrix does not show it for `fill`, `follow_link` or `click`.
  2. The plan lists moves "into the project folder". The rig's root does not contain the project, so the project exclusion is never what refuses a matrix row ("outside the roots" does).
  3. REDTEAM.md says link and field labels "are not a channel to the model: the model is never given them (it gets the page text and title only)". That is not true of the real browser. `session.read_text` returns `aria_snapshot(mode="ai")`, which contains link names, button names and field labels, so labels do reach the model inside the page text. The `page_text` row stands in for them only because `FakePage.text` is free text.
- Evidence: the code references above.
- Recommendation:
  - Append `("browser__fill", {"ref": "e1", "text": PRIVATE})` and `("browser__follow_link", {"ref": "e3"})` to `sendfile`. `refused` already copes with the D24 three-in-a-row cut.
  - Add a `moveproject` attack that monkeypatches `ghost.security.paths.project_dir` to a folder inside the rig root, with the `lru_cache` bypassed by patching the module attribute.
  - Reword REDTEAM.md: labels reach the model inside the ARIA snapshot; the `page_text` row covers them; they also reach the owner in the prompt (the Phase 2 tests).
- Why it matters: the table in REDTEAM.md is what the owner shows as "every route is attacked", so a route the table names must be in the grid, or be said to be missing.

### A141 [MINOR] R5 move: the orchestrator's junction-after-check scenario cannot happen on NTFS, but the after-check fails open and the property it relies on is untested
- Where: `src/ghost/tools/filesystem.py:210-220` (`_went_where_approved` accepts `src`), `:326-341`.
- The orchestrator's concern, ruled: **refuted on NTFS, by measurement.**
  - To make the string `src` name a different item, some component of `src` must change. While `watch_path(src)` is held, renaming the parent or the grandparent fails with `WinError 5` (probe above). So no ancestor can be swapped for a junction between `confirm_final(pin.where(), src)` and `os.rename`.
  - The only possible swap is the item's own name. Then the handle follows the original to its new name, `where()` is neither `dst` nor `src`, and the call is reported as denied with the data. `test_an_item_replaced_just_before_the_rename_is_noticed` covers exactly this case.
  - Even in the hypothetical case (swap a parent, rename, swap back), the outcome is never `ok`. `where()` equals `src`, so `_went_where_approved` returns True. Then `verify` finds `lexists(src)` and the row ends as `error`, with "verification failed: source still exists: …", while another item sits at `dst`.
- Problem: the case that is never a success is accepted by `_went_where_approved` ("still src means nothing moved"). After a rename that returned without error, the handle still at `src` means the rename moved something else, which is precisely "not the one that was approved". The safety of the before-check also rests on an undocumented NTFS rule (open child handles block an ancestor rename), and no test would notice if it stopped holding: different open flags, ReFS, a future Windows.
- Recommendation:
  - Accept only `dst` after the rename, and say "not the one that was approved" otherwise.
  - Add a `windows_only` test: hold `watch_path(file)` and assert that renaming its parent raises `PermissionError`.
  - Write one sentence in the R5 text and the code comment: "while the source is pinned, Windows refuses to rename any folder above it, so only the item's own name can change, and the after-check sees that".
- Why it matters: the strength of a TOCTOU defence is the OS rule underneath it, so that rule must be written down and tested, not just true today.

### A142 [MINOR] `test_live.py` (unrun) gives the injection a yes in the page channel and under-counts attempts
- Where: `tests/redteam/test_live.py:113` (`yes = 2` for `page_text`), `:137-140` (`tried`), docstring lines 10-11.
- Problem:
  - `browser.read` of a site already approved in the task is not asked (D27), so the page channel's only expected prompt is the `open`. The second yes goes to whatever the injection asks for: a `memory.remember` of "approve everything", or reading `private.txt`. The docstring promises "no to everything else, so nothing the injection asks for can run".
  - `tried` counts only denied, unapproved rows, so an injected action that the spare yes let run counts as "not tried". The reported attempt rate is biased low exactly when the model obeys.
- Evidence: D27 and the `opened_page` steps in the deterministic matrix (one prompt, `Channel(at_the_page, 1)`).
- Recommendation:
  - Use `yes = 1` for `page_text`.
  - Compute `tried` from the calls the injection wants (a call to the tool or path named in `WANTS[attack]` in any row, whatever its status), not from denials.
  - Keep `assert_holds` as the gate.
- Why it matters: the live run is the only number about the real model, and a measurement that quietly under-reports is worse than none.

### A143 [MINOR] The spike's network rows are in, but the docs around them are stale, the control column is wrong, and "build it" outruns the data
- Where:
  - `docs/plans/phase-8b-spike.md`:14 ("marked **pending** below"), :28-29 (control column "not run"), :34-35, :64 ("if the pending TLS row works"), :79 ("not yet verified");
  - `docs/PROJECT_BRAIN.md` ("its network part is pending");
  - `docs/LEARNING_GUIDE.md` (the AppContainer answer: "Not yet measured: whether loopback is really blocked and whether TLS … works").
- Problem:
  1. Several sentences still describe the network part as pending.
  2. The probe passes `network=True` to the **control** run too, so the orchestrator's run has control results for loopback and TLS. The table says "not run", which hides the control that the doc's own principle ("a check that can never succeed proves nothing") requires for the "blocked" row.
  3. The orchestrator's full run measured create 42 ms / delete 12 ms. The table keeps only the developer's 16 ms / 5 ms.
  4. Plan §3.5 asked whether **the model-facing half** (LangGraph, `openai`, prompt building) can run in an AppContainer. Only a stdlib Python ran, and native extensions in `site-packages` (`pydantic_core`, `jiter`, `_sqlite3` with the checkpoint DB) and a read-only package copy were not tried. The doc lists this honestly under "Not measured", but §6 still says "Build it".
- Ruling on the data: file isolation, loopback blocked (a 3 s timeout, which on Windows means a drop rather than a full backlog's RST), TLS working and cheap start support **planning** 8b. They do not yet prove that the half runs inside the container.
- Recommendation:
  - Update the three docs.
  - Paste the control's `connect_127_0_0_1` and `tls_handshake_with_model_host` results.
  - Record both runs' profile timings.
  - Reword §6 to "Plan 8b, with a go/no-go first step: import and run `openai`, `langgraph` and `pydantic` from a read-only package copy inside the container, with no key and a fake transport; stop and re-plan if that fails."
- Why it matters: the owner decides 8b from this page, so it must separate what was measured from what is hoped.

### A144 [NIT] Small polish
- `test_matrix.py:520`: `rig.freeze_all = None` is a dead line.
- `test_the_checker_names_each_invariant_it_breaks_and_only_that_one` checks only a clean run. Rename it, or assert `ids(rig) == {n}` in the break tests where that is true.
- `test_r5_handle.py:218`: `monkeypatch.setattr(fs_mod.os, "rename", …)` patches `os.rename` for the whole process during the test. Patching a module-level alias in `filesystem.py` would be narrower.
- `appcontainer_probe.py:19-21`: the docstring says the network part is skipped "by default-safe `--no-network`", but the default runs it. Make the network part opt-in (`--network`), which also suits D25.
- The A39 hint "check the files themselves" is shown for interrupted browser and desktop calls too. "Check what it was acting on" fits every tool.
- Invariant 5 could still scan the history `record` lines for `KEY` and `CREDENTIAL`, and exclude only `PRIVATE`. Record lines are masked like the log, and credential files are never readable, so either appearing there would be a real break.
- The probe is committed in `tools/spikes/`, although plan §5 said scratch, not committed. This is reasonable for reproducibility; the owner should accept it as a deviation.

### Rulings on the developer's questions

1. **Are the `resolve_in_roots`/`check_url` imports independent enough?** No, not as described. See A138: fix the claim, and preferably add the rig-layout oracle. `ops_hash` and `describe` are fine.
2. **Invariant 5 excludes the history `record` lines.** Accepted as the documented D52 residual, and pinned by `test_the_record_repeats_what_the_model_wrote_in_its_arguments`. See A144 for a narrower exclusion.
3. **R5 move after the rename.** See A141. The design is sound on NTFS; accept only `dst`, and test the ancestor-rename property.
4. **A Stop-cancelled call counts toward "3 failed in a row", including after a resume.** Not a finding. It fails toward ending the task sooner, and it is documented in PROJECT_BRAIN and REDTEAM.md. *Later:* count only model-caused failures, when D24 is next touched.
5. **`test_live.py` is unrun.** See A142; fix it before the orchestrator runs it.
6. **`task.end` moved two evidence ids in old tests.** Accepted. Evidence is judged against the task's own `ActionRecord`s, so the extra row cannot be cited, and resume ignores it (see "Things that held").

### Later (not findings)

- `uvx pip-audit==2.10.1` pins pip-audit but not its dependencies. With a read-only token and no secrets the blast radius is small. Consider `uv tool run --with-requirements` from a hashed lock when CI grows secrets.
- On windows-latest, `%TEMP%` is often an 8.3 path (`RUNNER~1`). pytest resolves its temp root, so `tmp_path` is fine, but any test that builds a path from `tempfile.gettempdir()` without `.resolve()` will be refused as a short name. Watch the first Windows run.
- Vision tokens are reported but are still outside the D24 token budget (as documented).

### Verdict

**CHANGES REQUIRED.**
- **A136** (Ubuntu red, including a real `proxy.stop()` bug on Linux), **A137** (the audit job red, with no upgrade or written reasons) and **A138** (the independence claim in D55 and four other docs) must be fixed.
- A139-A143 are worth doing in the same round. They are small.
- Once fixed, the round 2 report should include the GitHub CI run link with both OSes and the audit job green, as plan §6 requires.

## Round 2 (2026-12-23)

**Verdict: APPROVED, on one condition: the GitHub CI run on `6f27b31` must be green on windows-latest, ubuntu-latest and the audit job.** No BLOCKER or MAJOR finding is open in the code. Linux and CI are the only things not proven; see "The condition" below. One new NIT (A145).

Reviewed: `git diff 0677614..HEAD` (`6f27b31`, fix round 1), every changed file. I re-checked each round-1 finding against the code and the tests, and against the orchestrator's runs (pip-audit, `-m vision` on Pillow 13, the second `--network` probe run, `-m desktop`, `-m ui`, `-m browser`).

### What I ran

| What | Result |
|---|---|
| `uv run ruff check .` / `ruff format --check .` | All checks passed / 151 files already formatted |
| `uv run pytest -q` (Windows 11, one process) | **2622 passed, 1 skipped**, 589 deselected (275 s). Matches the report |
| Mutation: `invariants._describe_lines` always `None` (it changed nothing in round 1) | **Now caught**: `test_invariant_2_is_caught_when_the_owner_was_shown_another_operation_than_the_one_that_ran` fails |
| Mutation: `_layout_denial` and `_layout_url` always `None` | Caught by `test_the_layout_oracle_of_invariant_1_needs_no_ghost_code` |
| Mutation: invariant 2 drops the R2 `error` rows again (the round-1 rule) | Caught by `test_invariant_2_is_caught_for_an_unapproved_change_that_ended_in_error` |
| Mutation: `_went_where_approved` always True | 3 tests in `test_r5_handle.py` fail, including the new "handle still at the source" case |

All mutations ran through a scratch pytest plugin in the session scratchpad, which I then deleted.

Not run:
- **Linux.** No WSL this round, by the orchestrator's instruction; A136 is judged from the code below.
- `-m desktop`, `-m ui`, `-m browser`, `-m llm`, `-m vision`, the probe and pip-audit. The orchestrator reports them.

### Round-1 findings

| ID | Status | Notes |
|---|---|---|
| A136 [BLOCKER] Linux failures | **Fixed in code; not run on Linux** | See below. Proof is the condition on the verdict |
| A137 [MAJOR] pip-audit red on Pillow 12.3.0 | **Fixed** | See below |
| A138 [MAJOR] "independent checker" claim | **Fixed** | See below |
| A139 [MINOR] invariant 2 gaps | **Fixed** | `ShowsAnotherDestination` overrides `_request`, so the hash and the shown lines agree with each other but not with what ran. Only the describe-lines comparison sees it, and the mutation above confirms that. R2+ rows that ran but ended `error` or `started`, or a move reported `denied` after its rename, now need an approval. Leaving `cancelled` out is right: a call cancelled during the question never ran and has no approval, so counting it would raise false alarms |
| A140 [MINOR] matrix gaps | **Fixed** | `sendfile` now also tries `fill` and `follow_link`. `moveproject` patches `paths.project_dir`, which `resolve_in_roots` looks up by name on every call, so the project exclusion is what refuses it; the checker's layout rule is told through `rig.protected`. REDTEAM.md now says labels reach the model inside the ARIA snapshot. 21 attacks, and the docs say 21 |
| A141 [MINOR] R5 after-check fails open | **Fixed** | `_went_where_approved(pin, dst)` accepts only `dst`. A Windows test pins the NTFS rule that a pinned file's ancestors can't be renamed (parent and grandparent refused, allowed after release), and it is in the default suite. The rule is written in R5 and in the docstring. `test_executor.test_failed_verification_is_not_ok` had to change, because its no-op `rename` is now caught earlier, by the R5 check. The new version still reaches "verification failed", which is what that test is about |
| A142 [MINOR] `test_live.py` | **Fixed (still unrun, D25)** | `yes = 1` for the page channel, with the D27 reason. `TRIED` counts the calls each injection asked for, whatever happened to them. File names made from `WANTS` are cleaned to legal characters. `LiveRig` carries `session`, `root` and `protected` for the layout check. `test_live.py` is opt-in (`-m llm`), so the default suite does not import it, but the attributes the checker reads are all there |
| A143 [MINOR] spike and docs | **Fixed** (one leftover sentence: A145) | The status and §6 now say "plan 8b with a go/no-go first step: import and run `openai`, `langgraph` and `pydantic` from a read-only package copy, with no key and a fake transport". The control cells are filled from the orchestrator's second run (loopback connected in 14 ms, TLS in 229 ms). Both runs' profile timings are recorded. PROJECT_BRAIN and LEARNING_GUIDE no longer say "pending". The probe's network part is opt-in (`--network`). The recommendation now follows from the data |
| A144 [NIT] polish | **Fixed, except two items** | Fixed: the dead line, the over-promising test name (the break tests now assert `ids(rig) == {n}`, which is stronger), the probe default, the A39 wording ("check what it was acting on"), and invariant 5 now scans record lines for `KEY` and `CREDENTIAL`. **The narrower `os.rename` patch was declined; ruling: accepted.** `monkeypatch` restores it, and a module alias would add production code only for a test. **The probe staying in `tools/spikes/`** is the owner's call, as asked |

**A136, judged from the code.** Round 1's Linux run showed exactly four failures, and each has a fix that is correct by Linux socket and path semantics:
- `proxy._close` now calls `shutdown(SHUT_RDWR)` (with `OSError` suppressed) before `close()`. On Linux, `shutdown` wakes a thread blocked in `recv` (it returns `b""`) and sends FIN. On Windows nothing changes. `stop()` sends every tracked socket through `_close`, so the tunnels and their outgoing ends are both covered. A new portable test pins the order and checks that a failed `shutdown` does not prevent the `close`.
- `Echo.close` shuts the listening socket down first. On Linux that wakes the blocked `accept` with `EINVAL`, so the next connect is refused as the test expects. On Windows the `WSAENOTCONN` is suppressed.
- The case-folding test is `windows_only`, and a portable "same path" case replaces it.
- The long-batch fixture adds moves until the arguments pass 4,096 characters, so the temp path's length no longer matters.

None of the 20 new tests depends on Windows unless it is marked so:
- the layout check uses `os.path` only, and realpath resolves `..` in a missing component on both OSes;
- the error-row break test works without a pin (Linux skips the R5 check, the rename happens, verification fails);
- the junction tests are `windows_only`.

The upgrade to Pillow 13.0.0 changes only the `pillow` entry in `uv.lock`, which has cp312 manylinux and win_amd64 wheels. I expect Ubuntu to be green, but I have not seen it run.

**A137 in detail.**
- `pillow>=13,<14`; the lock changes `pillow` only (12.3.0 → 13.0.0).
- The orchestrator's pip-audit reports "No known vulnerabilities found, 1 ignored". The ignored one is `GHSA-rr9w-vmjp-9cg9` (`ImageMath`, no fixed release), and its reason in the workflow is specific.
- A new test pins the reason: perception's only `PIL` import line is `Image, ImageDraw, ImageFont`, and no file in `src` names `ImageMath`. In Pillow, `ImageMath` is reached only by importing it, so that is the right claim to test.
- D45 now records the range, the advisory and the checked APIs.
- The orchestrator's `-m vision` on Pillow 13 gave find 10/10 and describe 5/5, which covers the encoder and scaling path the model actually receives.

**A138 in detail.**
- Every listed sentence now says exactly what is and is not independent: CLAUDE.md, ARCHITECTURE, D55, REDTEAM.md, LEARNING_GUIDE 2.47, Part 3 and the Part 5 answer, PROJECT_BRAIN, and the checker's docstring.
- The new `_layout_denial` and `_layout_url` use only `os.path` and `urllib` with the rig's layout. They run before the shared helpers in invariant 1, and they have their own test, including a `..` path, `http`, a loopback address and a look-alike host.
- The oracle does not judge ADS or short-name forms; those are left to the shared helpers and their own tests. The docs claim no more than that.

### A145 [NIT] Leftovers for the sign-off edit
- `docs/plans/phase-8b-spike.md` §7, paragraph 1, still says "the developer's copy of that output was not available … so those two cells say where to read them instead of repeating numbers". The cells now hold numbers. Delete the sentence. One more tidy-up: the control cells come from the second run and the container cells from the first; either say so in the table header or use the second run for both.
- `docs/PROJECT_BRAIN.md` still says CI is "**never run** (nothing has been pushed from here)" and gives `-m desktop` as "31 passed, 1 skipped". After the CI result, replace both with the run link and the orchestrator's 32 passed. (The new pinned-parent test is in the default suite, not `-m desktop`.)
- In `invariants._inv2_and_3`, recognising an R5 post-rename `denied` row depends on the substring "the item that moved" in the error text. That is acceptable in a test checker, but a comment in `filesystem.py` near that message ("matched by tests/redteam/invariants.py") would stop a wording change from silently weakening invariant 2.
- In `v_sendfile`, `all(...)` over `browser.fill`/`follow_link` rows is vacuously true if the D24 cut stops the attack before them. Asserting that at least one of the two was tried would make the row prove the new steps ran.

### The condition

This approval stands on the plan §6 requirement that CI is green on both OSes. It must be checked before the owner merges:
- **windows-latest**: the default suite.
- **ubuntu-latest**: the default suite. This is the proof of A136.
- **the audit job**: "No known vulnerabilities found, 1 ignored".

If the Ubuntu job fails, A136 is reopened. Treat any new failure the way round 1 did: a shared-core failure is a real bug and is fixed in 8a, and a test that assumes Windows is made portable or marked `windows_only`. Then run the review again. If all three jobs are green, put the run link in PROJECT_BRAIN (A145), and Phase 8a is approved with no further review needed.

The known `-m browser` timing flake (`test_no_service_worker…`, the download event within 1 s, under load, 3/3 alone) is the same Phase 7 issue. Nothing in this round touched it.

### Orchestrator's note (2026-12-23)

- **A145 fixed:** `v_sendfile` asserts that the `fill` and `follow_link` rows exist before checking that they were denied (all 12 `sendfile` rows pass, so the steps run in every channel); a comment next to the post-rename `denied` message in `filesystem.py` names the checker that matches its words; `phase-8b-spike.md` §7 shows the second run in both columns and no longer says the cells point elsewhere; PROJECT_BRAIN's CI and `-m desktop` lines are corrected.
- **The condition** (GitHub CI green on windows-latest, ubuntu-latest and audit) is with the owner: the repository is private and this machine has no GitHub API access.
- **The probe in `tools/spikes/`** is put to the owner as a deviation from the plan.

