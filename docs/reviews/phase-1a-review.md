# Phase 1a review: secured filesystem tools

**Reviewer:** Principal Architect (`ghost-architect`)
**Plan:** [docs/plans/phase-1a.md](../plans/phase-1a.md) (approved 2026-12-17, D11–D14)
**Baseline:** `4fdd0d1`; all Phase 1a work uncommitted on branch `phase-1a`

## Round 1 (2026-12-17)

**Verdict: CHANGES REQUIRED** (2 BLOCKER, 1 MAJOR)

### Verification (run by the reviewer)

```
uv run ruff check .          -> All checks passed!
uv run ruff format --check . -> 36 files already formatted
uv run pytest -q -rs         -> 173 passed, 1 skipped in 3.51s
                                SKIPPED tests\test_paths.py:68: symlinks not permitted here
```

These match the developer's report. All probes below ran in throwaway `%TEMP%\ghprobe_*` directories, with `HOME`/`USERPROFILE`/`APPDATA`/`LOCALAPPDATA` pointed into them. All of them have been deleted, and so has the developer's `%TEMP%\gh_smoke` (checked for reparse points first). No real user folder was touched.

### What was checked

- I read every new file in full: `tools/base.py`, `tools/filesystem.py`, `security/{__init__,paths,policy,approval}.py`, `executor.py`, `storage.py`, and all six new test files.
- I read the diffs: `__main__.py`, `tools/__init__.py`, `tools/system.py`, `conftest.py`, `test_cli.py`, README, DECISIONS, PROJECT_BRAIN, ROADMAP and LEARNING_GUIDE.
- I ran adversarial probes against path scope, the approval prompt, the policy's path discovery, the executor's audit guarantees and the move verifier.

### Plan conformance

Everything in §2–§12 is delivered, and nothing from later phases. The ten declared deviations are reasonable. Several improve on the plan:

- `Decision.paths` plus `ToolContext.decided` gives a per-argument TOCTOU guard.
- `describe()` is required for R2+.
- `.`/`..` components are rejected outright.

Deviation 8 (R0/R1 calls are not fail-closed) is consistent with D12, which scopes fail-closed auditing to mutating tools.

### Findings

### A1 [BLOCKER] Protected locations can be relocated by moving an ancestor, then read
- Where: `src/ghost/security/paths.py:388-395` (`resolve_in_roots`), used for `move_src` by `policy.decide` and `filesystem._do_move`
- Problem: the protected check only asks whether the target is **inside** a protected location (`key.is_relative_to(protected)`). It never asks whether a protected location is **inside the target**. A `move_src` that is an ancestor of the project dir, `data_dir` or a fixed credential location (`~/.config/gh`, `%LOCALAPPDATA%\Google\Chrome\User Data`, `%APPDATA%\Microsoft\Credentials`, `%APPDATA%\Mozilla\Firefox`, and so on) is therefore allowed. After the rename, the contents sit at a path that no longer matches the fixed list, and every R0/R1 tool reads them freely. Only the name-based rules (`.ssh`, `.aws`, `.gnupg`, `*.pem`, …) survive a rename. The plan says these locations are "always denied, even inside a root" (§4.2.3).
- Evidence: probe with root = a fake home:
  ```
  fs.read_text ...\Chrome\User Data\Local State   -> denied (protected location)
  fs.move ...\AppData\Local\Google -> ...\Goog2    -> ok   (one innocuous-looking approval)
  fs.read_text ...\Goog2\Chrome\User Data\Local State -> ok, returns the encrypted_key JSON
  fs.move ~\.config -> ~\cfg ; fs.read_text ~\cfg\gh\hosts.yml -> ok, returns "oauth_token: gho_..."
  fs.move ~\work -> ~\work2   (work\data = data_dir) -> ok; the audit DB is moved out of protection
  ```
  After the data-dir move, R0 calls run with **no** audit row ("audit write failed", tool result still ok), and R2 calls are refused. A fresh `ghost` process re-creates an empty `data/ghost.db`, so `ghost audit` shows no history. A hijacked model can use this to hide its trail. The prompt the user approves reads `move ...\AppData\Local\Google -> ...\Goog2`, with nothing that says it contains a browser profile.
- Recommendation: in `resolve_in_roots`, when `allow_root=False` (the `move_src` mode), also deny when any protected location (project dir, `credential_dirs()`, `denied`) is inside the resolved path: `_key(realpath(protected)).is_relative_to(key)`. Give it a distinct reason such as `"contains a protected location"`. Add tests that move an ancestor of `data_dir`, of the (monkeypatched) project dir and of an env-redirected credential dir; each must be denied with nothing asked.
- Why it matters: a deny-list that checks only "is this path under X" can be defeated by moving X's parent. Protected areas must be checked in both directions for any operation that relocates a tree.

### A2 [BLOCKER] The approval prompt can be spoofed with control characters in paths
- Where: `src/ghost/security/paths.py:329-354` (`_check_raw` rejects only NUL); `src/ghost/security/approval.py:528-531` (ops printed raw)
- Problem: `_check_raw` accepts every control character except NUL: `ESC`, `CR`, `LF` and the C1 range. It also accepts Unicode bidi overrides (U+202E). `realpath` keeps them in non-existent tails, `describe()` copies them into the op lines, and `CliApprover` writes them unescaped to the terminal. An untrusted caller can therefore make the prompt show something different from what will run. The plan's goal (§1.3) is that the prompt "shows the exact operation".
- Evidence: a probe batch of two moves. Item 0 is `move root\important -> root\gone` (valid). Item 1's `dst` is `root\zz` + `ESC[1A ESC[2K \r  move C：\…\a.txt -> C：\…\b.txt` (with a full-width colon, which passes the `:` rule). The prompt bytes sent to the terminal were:
  ```
  '  move ...\\root\\important -> ...\\root\\gone\n  move ...\\important2 -> ...\\root\\zz\x1b[1A\x1b[2K\r  move C\uff1a\\...\\a.txt -> C\uff1a\\...\\b.txt\n'
  ```
  On a VT terminal (Windows Terminal, VS Code, mintty, any Linux terminal) this moves the cursor up, erases item 0's line and prints a harmless-looking move in its place. With `y`, item 0 **ran** (`important exists: False, gone exists: True`), and item 1 then failed. On Windows the control characters make item 1 itself invalid, but the hidden item 0 is a valid op. On Linux (Phase 1c), control characters are legal in file names, so even a single op can be disguised.
- Recommendation: do both of these. They are cheap.
  1. In `_check_raw`, reject any character in `\x01-\x1f` and `\x7f-\x9f` (Windows already forbids 1–31 in names), with the reason `"control character"`. Then add tests for `\x1b`, `\r` and `\n`.
  2. In `CliApprover.ask`, render each op with every character that fails `str.isprintable()` escaped (e.g. `"".join(c if c.isprintable() else ascii(c)[1:-1] for c in op)`). This also covers bidi overrides (category Cf) and any future `describe()` text built from non-path arguments. Test that the printed prompt contains no `\x1b`, `\r` or `\u202e`.
- Why it matters: human approval is only a control if what the human sees is what runs. Every untrusted string shown in a security prompt has to be escaped, the same way HTML output is escaped.

### A3 [MAJOR] FsPath markers inside tuple, dict or `list[FsPath]` pass registration but are invisible to the policy
- Where: `src/ghost/tools/base.py:57-69` (`iter_path_args`), `:72-90` (`unmarked_path_fields`)
- Problem: the policy finds paths only through `iter_path_args`. That function walks direct `FsPath` fields, nested models and **lists** of models, and nothing else. The registration guard checks only field *names* against `path|dir|root|src|dst`. A field like `files: list[FsPath.read]`, `items: tuple[Item, ...]` or `items: dict[str, Item]` therefore registers cleanly, and the policy decides on it with **no path check at all**. What remains is whether the tool happens to call `ctx.resolve` itself. The current tools are not affected, but this is the core invariant of the framework ("the policy finds paths only through this marker"), and the next tool author will hit it.
- Evidence: probe with an R1 tool and the input `C:/Windows/win.ini`:
  ```
  T (items: tuple[Item, ...])  registered | decide: allow  paths={}
  D (items: dict[str, Item])   registered | decide: allow  paths={}
  L (files: list[FsPath.read]) registered | decide: allow  paths={}
  ```
- Recommendation: make registration fail closed. In `register()`, walk each field's annotation. Reject any `PathArg` marker, and any nested `BaseModel`, that sits somewhere `iter_path_args` cannot reach, i.e. anything other than a direct field, `Model`, `Model | None` or `list[Model]`. Alternatively, extend `iter_path_args` to the same set (tuple, dict values, lists of marked `str`), but the guard is still needed for whatever stays unsupported. While there, consider widening the name heuristic to `file|folder|target|dest`. Add registry tests for the three shapes above.
- Why it matters: a security check that silently sees nothing looks exactly like one that passed. The walker and the registration guard have to agree on the same schema shapes, or the gap between them is a bypass.

### A4 [MINOR] `_measure` follows junctions and ignores cancel and the deadline
- Where: `src/ghost/tools/filesystem.py:252-256` (called by `_do_move` before the rename and by `_verify_item` after)
- Problem: `os.walk` follows Windows junctions (Python's `islink` is false for them). `_measure` has no `ctx.check()`. Moving a directory that contains a junction loop, or a junction to a large tree, walks outside the roots and can run without bound. This breaks D11 (tools check cancel and the deadline between units of work), and a single Ctrl+C can't stop it.
- Evidence: a probe directory with two junctions pointing back at their parent. `_measure(d)` had not returned when it was killed at 20 s (the growth is exponential). `find_files` already avoids this with `_is_link`.
- Recommendation: walk the same way `find_files` does (prune `dirnames` with `_is_link`). Pass `ctx` in and call `ctx.check()` per directory. Count a junction as one entry, which is also what `os.rename` moves. Add a junction test to `test_move_directory_checks_entry_count`.
- Why it matters: cooperative timeouts only work if every loop cooperates. One helper that doesn't defeats the guarantee.

### A5 [MINOR] KeyboardInterrupt skips the final audit write
- Where: `src/ghost/executor.py:119-135`; `src/ghost/__main__.py:99-102` (the second Ctrl+C deliberately raises `KeyboardInterrupt`)
- Problem: `execute()` catches `Exception`, and the audit write comes after that `try`, not in a `finally` (plan §7.8). A `BaseException` therefore escapes with no audit write. An R0/R1 call leaves **no row**, and an R2 row stays `started`. This contradicts "exactly one audit row per call" (§7) and the LEARNING_GUIDE wording.
- Evidence: probe tools that raise `KeyboardInterrupt` gave `t.r0 KeyboardInterrupt escaped execute()` and `rows: [('t.r2', 'started')]`; the R0 call has no row.
- Recommendation: move the final record/update into a `finally` block, or catch `BaseException`, set `status="cancelled"` and `error="interrupted"`, write the row and re-raise. Add a test with a tool that raises `KeyboardInterrupt`.
- Why it matters: the audit log is most valuable exactly when someone panics and hits Ctrl+C twice.

### A6 [MINOR] A path denial inside a tool is audited as `error`, not `denied`
- Where: `src/ghost/executor.py:227-228`; `filesystem._move_batch` converts `PathDenied` into `ToolError`
- Problem: "path changed since it was approved" is the TOCTOU guard firing, which is a security event. It is recorded as `status=error`, and the CLI exits with 1 instead of 3. Anyone filtering the audit log for denials will miss it. (The developer asked about this.)
- Recommendation: map `PathDenied` from `tool.run` to `status="denied"`. In a batch, keep the partial-result shape and report the observation as denied when the failing item's cause was a `PathDenied`. One test.
- Why it matters: an audit status is only useful if its categories mean the same thing everywhere.

### A7 [MINOR] Docs need corrections and one missing limitation
- Where: `docs/LEARNING_GUIDE.md` §2.4/2.4a/Q&A; `docs/PROJECT_BRAIN.md` known limitations
- Problem: once A1, A2 and A5 are fixed, the existing claims become true. Two items still need adding:
  1. `is_link_like` treats every reparse point as a link. On Windows 11, Documents, Desktop and Pictures are often OneDrive-redirected, with files and folders as cloud placeholders (reparse points). `find_files` will then not descend into those folders, and `list_dir` reports them as `link` with no size. This is very likely the owner's first real use case, and it isn't documented.
  2. The LEARNING_GUIDE's "how do you stop a hijacked LLM from reading `~/.ssh`" answer should mention the ancestor-move rule (A1), since that is the interview-worthy subtlety.
- Recommendation: add the OneDrive limitation to PROJECT_BRAIN's known limitations and to the `paths.py` entry in LEARNING_GUIDE Part 3. After the fixes, add a sentence on "protected areas are checked in both directions" (A1) and "approval text is escaped" (A2) to §2.4a/2.4c.
- Why it matters: the owner will repeat these docs in interviews and rely on them in daily use.

### A8 [NIT] `_verify_partial` swallows a verifier crash
- Where: `src/ghost/executor.py:257-269`
- Problem: on the main path, a crashing verifier gives `verified=False`. After a failed or cancelled batch, the same crash leaves `verified=None` ("nothing to verify"), which is not the same thing.
- Recommendation: set `obs.verified = call.verified = False` in the `except` branch.

### A9 [NIT] `_dump(raw_args)` runs outside the never-raises `try`
- Where: `src/ghost/executor.py:118`
- Problem: a Python caller that passes a dict with a circular reference gets a `ValueError` out of `execute()`. `default=str` covers everything else. Only in-process callers can trigger this.
- Recommendation: move that line inside the `try`, or wrap it with a fallback such as `repr(raw_args)[:ARGS_CAP]`.

### Answers to the developer's open questions

- **Ordering in `_execute`, and whether `ctx.decided` is enough for batches.** Yes, the ordering is sound: approve, re-decide, compare hashes, audit `started`, run. Each batch item re-resolves just before its rename and compares against the path approved for its own location, so a later item can't drift silently. The window left between `ctx.resolve` and `os.rename` can't be closed in userspace (R5, documented). The junction-retarget test shows the re-decide step working.
- **`:` rejection blocks legitimate Linux names.** Accepted for 1a per plan §4.1. *Later (1c):* make the ADS, reserved-name and 8.3 rules Windows-only through the platform seam, not with scattered `sys.platform` checks.
- **`is_link_like` treats all reparse points as links.** Conservative and correct for security; the documentation gap is A7. *Later:* `os.lstat(...).st_reparse_tag` lets you treat only `IO_REPARSE_TAG_SYMLINK` and `IO_REPARSE_TAG_MOUNT_POINT` as links and let cloud tags through.
- **`credential_dirs` with no OS branch.** Fine. Missing variables simply add nothing, and that keeps the core OS-neutral.
- **`fs.file_info` lstats the raw path.** Fine. The raw string has already passed `_check_raw` and scope, and only link-ness is revealed.
- **`PathDenied` reported as `error`.** See A6. **`_verify_partial` swallowing crashes:** see A8.
- **Tests that monkeypatch `os`.** Acceptable. The cross-volume proxy is a bit fragile but self-contained.
- **The approval hash covers only `describe()` lines.** Acceptable now, because both mutating tools' `describe()` include every semantic argument (`parents`, every src/dst). *Later:* when R2+ tools gain non-path arguments, add a registry test that changes each argument and asserts that `describe()` output changes.

### Later (not findings)

- `Executor.cancel` is one token per executor and is never reset. That's fine for single-shot CLI runs, but the Phase 3 agent loop needs a token per task.
- Defaults to `.env` only: `.env.local` and `.env.production` often hold secrets too. Consider `.env*` minus `.env.example`.
- `CliApprover`'s stale reader thread after a timeout fails safe (each `ask` has its own answer list), but in a long-lived process it will swallow the next line typed. Phase 6's UI approver replaces it.
- Moving a directory that contains a *second* allowed root removes that root out from under the configuration. It's an edge case; revisit when roots become editable.

### Strengths

- The choke point is real. Unknown tools, invalid arguments, denials, approval failures and crashes all produce an `Observation` and an audit row through one path. The policy is a small pure function with table tests.
- Resolve-then-check is done properly: raw-string rejection, then `realpath`, then a component-wise normcase comparison, plus a per-argument TOCTOU guard. The junction tests create real junctions, including one retargeted during approval.
- Fail-closed auditing, hash-bound batch approval, non-TTY deny with no `--yes`, and cooperative cancellation that returns partial `done`/`skipped` results are all implemented and tested in isolated `tmp_path` trees.

## Round 2 (2026-12-17)

**Verdict: CHANGES REQUIRED** (A3 is still open at MAJOR. Everything else is fixed, and there is one new MINOR.)

### Verification (run by the reviewer)

```
uv run ruff check .          -> All checks passed!
uv run ruff format --check . -> 37 files already formatted
uv run pytest -q -rs         -> 219 passed, 1 skipped in 4.23s
                                SKIPPED tests\test_paths.py:68: symlinks not permitted here
```

I re-read the changed code in full: `paths.py`, `approval.py`, `base.py` (walker and guard), `policy.py`, `_measure`/`_do_move`/`_move_batch` in `filesystem.py`, `executor.py`, and the new tests and doc sections. The probes ran in `%TEMP%\ghprobe_*` with the profile environment variables redirected there. Every probe directory and script has been deleted.

### Status of round-1 findings

| ID | Severity | Status | Evidence |
|---|---|---|---|
| A1 | BLOCKER | **Fixed** | I re-ran the round-1 probe with `LOCALAPPDATA` upper-cased and sources given in other cases (`GOOGLE`, `.CONFIG`, `Work`). The `AppData\Local\Google`, `~\.config`, data-dir parent, `AppData` and `AppData\Local` (inside a batch) moves are all `denied: … contains a protected location`, with **no prompt shown**. An unrelated `plain -> plain2` move still works. normcase is applied to both sides and the protected path is realpath'd, so case and junction variants hold. The tests cover credential, data-dir and project-dir ancestors, plus a negative test that ancestors are still readable. |
| A2 | BLOCKER | **Fixed** | The round-1 escape-code batch is now `denied: moves[1].dst: control or invisible character in path` before any prompt, and `important` was not moved. `printable("a\x1b[2K\r\u202eb\u200dc\xa0d")` returns `a\x1b[2K\r\u202eb\u200dc\xa0d` as literal escapes. Both layers are tested. |
| A3 | MAJOR | **Still open** (partly fixed) | See below. tuple, dict, `list[FsPath]` and Optional are now rejected, but four other shapes still pass registration and hide paths from the policy. |
| A4 | MINOR | **Fixed** | `_measure` prunes links per directory and calls `ctx.check()`. The junction-loop test passes. Post-move verification runs without `ctx`, but it is bounded now that links are pruned. |
| A5 | MINOR | **Fixed** | The audit write is in a `finally`, and a `BaseException` is recorded as `cancelled/interrupted` and re-raised. Tested for R0 and R2. |
| A6 | MINOR | **Fixed in code; test missing** (new finding A10) | Probe: a tool raising `PathDenied` gives `denied`, and `PathNotFound` gives `error`. A junction retargeted between batch items gives `denied: move 1 failed: path changed since it was approved`, with `done=1`, `verified=True`, the retargeted file untouched and the audit row `denied`. |
| A7 | MINOR | **Fixed** | The OneDrive limitation is in PROJECT_BRAIN and in LEARNING_GUIDE Part 3. The LEARNING_GUIDE now has "checked in both directions" in §2.4a and the Q&A, and "the prompt is escaped" in §2.4c. Both read accurately against the code. |
| A8 | NIT | **Fixed** | A verifier crash in `_verify_partial` now sets `verified=False`. Tested. |
| A9 | NIT | **Fixed** | `_dump` is inside the `try`, with a `repr` fallback. Tested. |

### A3 [MAJOR, still open] The registration guard misses TypedDict, dataclass, NamedTuple and type-alias shapes
- Where: `src/ghost/tools/base.py`, `_has_marker_or_model` / `_model_of` / `unmarked_path_fields`
- Problem: the new guard is a *deny-list* of shapes. It looks for a `PathArg` or a `BaseModel` by recursing through `typing.get_args`. A `TypedDict`, a stdlib `@dataclass`, a `NamedTuple` or a PEP 695 `type` alias carries its `FsPath` fields in its own annotations, where `get_args` returns nothing. The guard therefore sees no marker. Pydantic accepts all four as field types, and `iter_path_args` never walks them, so the policy still finds no path.
- Evidence: probe with an R1 tool and the input `C:/Windows/win.ini`, outside the root:
  ```
  list[TypedDict]  REGISTERED decide: allow paths={}
  list[dataclass]  REGISTERED decide: allow paths={}
  NamedTuple       REGISTERED decide: allow paths={}
  type alias       REGISTERED decide: allow paths={}
  ```
  All eight current tools still register.
- Recommendation: turn the guard into an **allow-list**, which is fail-closed by construction. For every field annotation, accept only these:
  - a field-level `FsPath` (the marker in `info.metadata`);
  - plain scalars (`str`, `int`, `float`, `bool`, `None`), `Literal[...]` and `Enum` subclasses, and `list[...]` / `X | None` of those;
  - a `ToolArgs` subclass, or `list[ToolArgs subclass]`, recursing into it.

  Reject everything else with "unsupported shape", including any other class, origin or alias object, and any `PathArg` that isn't at field level. This is about 15 lines and replaces both helpers. Add the four shapes above to `test_path_shapes_the_policy_cannot_see_are_rejected`.
- Why it matters: a deny-list of known-bad shapes is always one shape short. A security guard has to name what is allowed and refuse the rest.

### A10 [MINOR] A6's denied/error mapping has no test through the executor
- Where: `tests/test_executor.py` (no test raises `PathDenied` or `PathNotFound` from `tool.run`, or exercises `ToolError.denied` in a batch)
- Problem: the mapping works (probe above), but nothing would fail if it regressed. This is the audit classification of the TOCTOU guard firing.
- Recommendation: add two tests.
  1. Custom R0 tools raising `PathDenied` and `PathNotFound`, asserting `denied` and `error` respectively.
  2. The end-to-end batch case: a wrapper around `_do_move` that retargets a junction after item 0 runs. Assert `status == "denied"`, `done` has length 1, the retargeted file is untouched, and the audit row is `denied`. This also gives the plan's per-item TOCTOU guard its first executor-level test.
- Why it matters: a security branch with no test is one refactor away from silently disappearing.

### Checks requested by the orchestrator

- **Case and normcase in the ancestor check:** correct. `_key` normcases both `key` and the realpath'd protected path, and the upper-cased `LOCALAPPDATA` and mixed-case sources were all denied.
- **Does rejecting Cf characters break legitimate names?** Somewhat. These are refused:
  - emoji ZWJ sequences (`👨‍👩.txt`);
  - names using ZWNJ (U+200C), which is normal in Persian and used in some Indic scripts;
  - soft hyphen (U+00AD);
  - a leading BOM.

  Composed and decomposed accents (`é` + U+0301) and NBSP are allowed. The failure is closed: `find_files` counts such entries as `skipped_by_policy` and the path tools deny them. I accept this for 1a. See Later.
- **Does the A3 rule reject any current tool?** No. All eight register.

### Later (not findings)

- Cf rejection: if this bites in practice, narrow it to the dangerous subset (bidi controls U+202A–U+202E and U+2066–U+2069, U+200B, U+FEFF) and allow ZWJ/ZWNJ. The prompt escaping already makes them harmless on screen.
- The round-1 Later items still stand (per-task cancel token, `.env*`, stale CliApprover reader thread, a second root inside a moved directory, `st_reparse_tag`, Windows-only raw rules behind the platform seam for 1c, a describe-covers-all-args registry test).

## Round 3 (2026-12-17)

**Verdict: APPROVED** (no BLOCKER or MAJOR open; one NIT, A11)

### Verification (run by the reviewer)

```
uv run ruff check .          -> All checks passed!
uv run ruff format --check . -> 37 files already formatted
uv run pytest -q -rs         -> 235 passed, 1 skipped in 4.28s
                                SKIPPED tests\test_paths.py:68: symlinks not permitted here
```

### Status of round-2 open findings

| ID | Severity | Status | Evidence |
|---|---|---|---|
| A3 | MAJOR | **Fixed** | `unmarked_path_fields` is now an allow-list (`_plain_ok`, `_is_args_model`). Every unknown shape falls through to "unsupported shape". The probe results are below. |
| A10 | MINOR | **Fixed** | `test_executor.py` has executor-level tests for `PathDenied` (`denied`) and `PathNotFound` (`error`), one audit row each, and for a batch with a path denial. `test_junction_retargeted_between_batch_items_is_denied` (Windows-only) asserts `denied`, `done=1`, `failed[0].index=1`, one skipped, `verified=True`, both junction targets untouched, `moved.txt` absent and a single `denied` row. `test_cli.py` checks exit 3 and exit 1. All of them run and pass. |

### A3 re-probe

I registered an R1 tool with a field `things: <shape>` for each shape below.

**Refused** (register raised `ValueError`):
- `list[TypedDict]`, `list[dataclass]`, `NamedTuple`;
- the PEP 695 aliases `type A = list[Item]` and `type S = str`;
- `Optional[FsPath.read]`, `FsPath.read | None`, `list[Annotated[str, PathArg]]`;
- `collections.abc.Sequence[Item]`, `Any`, `object`, `dict`, `Item | None`;
- a `ToolArgs` subclass whose own field is `tuple[Item, ...]`, and `list[` that subclass `]`;
- a plain (non-`ToolArgs`) nested `BaseModel`, `RootModel[list[Item]]`, `list[list[Item]]`.

A `str` subclass doesn't get that far: Pydantic refuses to build the model.

**Registered:**
- `Item`, `list[Item]`, `typing.List[Item]`, `Annotated[list[Item], Field(min_length=1)]` (Pydantic moves `Field` into `info`);
- `Literal[...]`, an `Enum`, `list[str]`.

Every registered shape is one that `iter_path_args` walks, or one that can't hold a caller-supplied path (a `Literal` or `Enum` value is fixed by the developer). String annotations under `from __future__ import annotations` (my probe module used it) are resolved by Pydantic before the guard runs. An unresolved forward reference would reach the guard as a `ForwardRef` and fall through to "unsupported". All eight current tools still register.

A self-referential model (`kids: list[Tree]`) makes registration raise `RecursionError`. That fails closed, since no such tool can register, so it is not a finding. Its error message is ugly; see Later.

### A11 [NIT] `register()` doesn't require `args_model` to be a `ToolArgs`
- Where: `src/ghost/tools/base.py`, `ToolRegistry.register`
- Problem: nested models must be `ToolArgs` (`extra="forbid"`), but the top-level `args_model` is only type-hinted. A probe registered a plain `BaseModel` with `extra="allow"`. Extra keys then land in `model_extra`, where `iter_path_args` never looks. Exploiting this needs a tool author to step outside the base class *and* read `model_extra`, and `test_registry` already asserts `extra="forbid"` for the built-in tools. That is why this is a NIT.
- Recommendation: in `register()`, raise unless `issubclass(tool.args_model, ToolArgs)`. One line plus one test. Fold it into Phase 1b.
- Why it matters: the guard should cover the top-level model as strictly as the nested ones.

### Final status of all findings

| ID | Severity | Final status |
|---|---|---|
| A1 | BLOCKER | Fixed (round 1) |
| A2 | BLOCKER | Fixed (round 1) |
| A3 | MAJOR | Fixed (round 2) |
| A4 | MINOR | Fixed (round 1) |
| A5 | MINOR | Fixed (round 1) |
| A6 | MINOR | Fixed (round 1; tested in round 2 via A10) |
| A7 | MINOR | Fixed (round 1) |
| A8 | NIT | Fixed (round 1) |
| A9 | NIT | Fixed (round 1) |
| A10 | MINOR | Fixed (round 2) |
| A11 | NIT | Open, optional (suggested for Phase 1b) |

### Later (carried forward; not findings)

- Catch `RecursionError` in `register()` and report "recursive models are unsupported" in plain words.
- From round 2: narrow the Cf rejection if ZWJ/ZWNJ names matter in practice.
- From round 1:
  - a per-task cancel token for the Phase 3 loop;
  - `.env*` secret patterns;
  - the stale CliApprover reader thread;
  - a second root inside a moved directory;
  - `st_reparse_tag` for OneDrive placeholders;
  - Windows-only raw-path rules behind the platform seam for 1c;
  - a registry test that `describe()` covers every argument.
