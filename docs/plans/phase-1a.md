# Phase 1a plan: secured filesystem tools

**Status:** approved by the owner 2026-12-17, including D11–D14
**Baseline:** commit `8a29e5c` (Phase 0); 27 tests pass and ruff is clean (checked 2026-12-17)
**New dependencies:** none (stdlib `sqlite3`, `pathlib`, `os`, `hashlib`, `threading`, `fnmatch`)

## 1. Goal

This phase adds the first real actions on the computer, and every one of them goes through the executor.

When the phase is done, `ghost run-tool fs.move '{"src": "...", "dst": "..."}'`:

1. validates the arguments;
2. checks that both paths are inside `GHOST_ALLOWED_ROOTS`;
3. shows the exact operation and asks for approval;
4. moves the file without overwriting anything;
5. verifies the result;
6. records the call in SQLite.

Every other way of calling a tool (tests now, the LLM in Phase 3) uses the same `Executor.execute()`.

**Out of scope:** delete, overwrite, copy, writing file contents, the LLM, the desktop and the browser.

## 2. Modules

| File | Contents |
|---|---|
| `src/ghost/tools/base.py` | `RiskTier`, `FsPath`, `Tool`, `ToolContext`, `Observation`, `ToolRegistry` |
| `src/ghost/tools/filesystem.py` | The seven `fs.*` tools and their `register(registry)` |
| `src/ghost/security/paths.py` | `resolve_in_roots()`, `PathDenied`, the fixed list of credential locations |
| `src/ghost/security/policy.py` | `decide()`, a pure function that returns `Decision(verdict, reason)` |
| `src/ghost/security/approval.py` | `ApprovalRequest`, `Approver` protocol, `CliApprover`, `ops_hash()` |
| `src/ghost/executor.py` | `Executor`, `CancelToken` |
| `src/ghost/storage.py` | `AuditLog`, which writes the SQLite `audit` table |
| `src/ghost/__main__.py` | New commands: `ghost tools`, `ghost run-tool <name> '<json>'`, `ghost audit [--limit N]` |

The existing `tools/system.py` is registered as `sys.info` (R0), so `ghost info` and the executor share one implementation.

## 3. Core types (`tools/base.py`)

- **`RiskTier`** is an `IntEnum` from `R0` to `R4`, with the meanings in the CLAUDE.md tier table.
- **`FsPath`** is `Annotated[str, PathArg(mode)]`, where `mode` is `"read"`, `"write_new"` or `"move_src"`.
  - Every argument that names a path must use this type, because the policy finds paths only through this marker.
  - A test walks every registered tool's `Args` model and fails if any field whose name contains `path`, `dir`, `root`, `src` or `dst` is not an `FsPath`.
- **`Tool`** is a frozen dataclass with these fields:
  - `name`
  - `description`
  - `args_model`: a Pydantic model with `extra="forbid"`
  - `risk`
  - `run(args, ctx) -> dict`
  - `verify(args, result, ctx) -> Verification | None`
  - Registration fails if `risk >= R2` and `verify` is missing.
- **`ToolContext`** holds the resolved roots, the `CancelToken` and a `deadline` (a monotonic time).
- **`Observation`** has these fields:
  - `ok`
  - `tool`
  - `data`: a dict
  - `error`: a string or `None`
  - `verified`: `True`, `False` or `None` (`None` means there is nothing to verify)
  - `audit_id`
  - It is the only thing the executor returns. Exceptions never escape `execute()`.
- **`ToolRegistry`** maps names to tools. `register` refuses duplicate names, and `schemas()` returns JSON Schema for Phase 3.

## 4. Path scope (`security/paths.py`)

`resolve_in_roots(raw: str, roots, *, must_exist: bool) -> Path` either returns the resolved path or raises `PathDenied(reason)`.

### 4.1 Checks on the raw string (before any filesystem call)

The path is rejected if it:

- is empty or contains NUL;
- uses one of these prefixes:
  - `\\?\` or `\\.\` (Windows device and long-path prefixes);
  - `\\` or `//` (UNC network paths);
- contains `:` anywhere except a drive letter at index 1. This blocks ADS (`a.txt:s`, `a.txt::$DATA`);
- has a component whose stem (the part before the first dot) is a reserved name, in any case: `CON PRN AUX NUL COM0-9 LPT0-9 CONIN$ CONOUT$`;
- has a component ending in `.` or a space. Windows strips these silently, so they create aliases;
- has a component matching `~\d`, which may be an 8.3 short name.
  - This rule is deliberately conservative: real names containing `~1` are refused too.

**Relative paths** are rejected. After `expanduser()`, the path must be absolute, so the model always states exactly what it means.

### 4.2 Resolution and scope

1. **Resolve.** `os.path.realpath(p)` follows symlinks and junctions. For a path that doesn't exist yet, it resolves the deepest existing parent.
2. **Compare with the roots.** The resolved path must be inside a root, comparing `os.path.normcase` forms component by component (`Path.is_relative_to` on normcased paths).
   - This makes the check case-insensitive on Windows.
   - `C:\a\docs-evil` is **not** inside `C:\a\docs`.
3. **Always denied, even inside a root:**
   - the project directory: the first parent of `ghost.__file__` that contains `pyproject.toml`;
   - `settings.data_dir`, which holds the audit DB;
   - the credential locations:
     - `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config/gh`;
     - `%APPDATA%\Microsoft\Credentials`, `%LOCALAPPDATA%\Microsoft\Credentials`, `%APPDATA%\Microsoft\Protect`;
     - Chrome, Edge and Firefox profile folders;
     - any file named `.env`, `id_rsa*`, `id_ed25519*`, `*.pem`, `*.key` or `*.kdbx`.
4. **The root itself** may be listed or read, but it can never be a `move_src`.

### 4.3 Avoiding a time-of-check/time-of-use gap (risk R5)

The policy resolves paths at decision time. Each mutating tool calls `resolve_in_roots` again immediately before acting, and aborts if the result changed.

For approved batches, the executor recomputes the ops hash from the re-resolved paths (see §6).

## 5. Policy (`security/policy.py`)

`decide(tool, args, ctx) -> Decision` contains no I/O beyond the path resolution in §4 and never calls an LLM. The rules apply in this order; the first match wins:

1. Unknown tool → **DENY**.
2. `risk == R4` → **DENY**.
3. Any `FsPath` argument raises `PathDenied` → **DENY**, with that reason.
4. `R0`/`R1` → **ALLOW**.
5. `R2`/`R3` → **ASK**.

**Policy tests** call `decide()` directly with table-driven cases. They need no executor or filesystem beyond `tmp_path`.

## 6. Approval (`security/approval.py`)

- **`ApprovalRequest`** holds the tool, the tier, a human-readable `ops` list (resolved `src → dst` lines) and `ops_hash`.
  - `ops_hash` is the SHA-256 of the canonical JSON (`sort_keys`, no whitespace) of the resolved op list.
- **`Approver.ask(request) -> ApprovalResult`** returns the approval and the hash it was given for.
- **`CliApprover`:**
  - It prints the tier, the tool and **every** op.
  - It reads `y/N` with a timeout (default 120 s). The read runs on a daemon thread joined with that timeout.
  - A timeout, EOF or Ctrl+C counts as **deny**.
  - If **stdin is not a TTY, it denies at once.** Piped `yes` can't approve anything, and there is no `--yes` flag.
- **Binding the approval to the op list:** the executor runs only if the approved hash equals the hash recomputed just before running. Otherwise it denies with `approval does not match operations`.
- **Tests** use a `FakeApprover`. The real `CliApprover` is tested by injecting stdin and a TTY flag.

## 7. Executor (`executor.py`)

`execute(tool_name: str, raw_args: str | dict, *, caller: Literal["cli", "agent", "test"]) -> Observation` runs these steps in order:

1. Look up the tool.
2. Validate the arguments: `model_validate_json` for a string, `model_validate` for a dict.
   - A validation error becomes `Observation(ok=False, error=<pydantic message>)`. That message is what lets the model fix its call in Phase 3.
3. Get the policy decision.
4. Ask for approval if the decision is ASK.
5. **Write the audit row before acting.** For `R2+` tools, the executor inserts a `started` row before running. If that insert fails, the tool **does not run**: no unaudited mutation.
6. Run the tool with a `ToolContext`.
   - **Timeouts are cooperative.** Tools check `ctx.cancel` and `ctx.deadline` between units of work (per directory entry, per batch item).
   - Python can't safely kill a thread, and reporting "timed out" while a move silently completes would be a lie.
   - A single long `os.rename` is atomic and fast on the same volume.
7. Verify (mutating tools only). Failed verification gives `ok=False, verified=False`.
8. Finish the audit row in a `finally` block.

**Exactly one audit row per call,** for every outcome: unknown tool, invalid args, denied, user denied, approval mismatch, error, cancelled, success.

**Ctrl+C** in the CLI sets the `CancelToken`. A running batch stops before its next item, and the observation reports what was done.

## 8. Audit log (`storage.py`)

`AuditLog(db_path)` uses stdlib `sqlite3`. The DB is `data_dir/ghost.db`, and the table is created on first use. Columns:

- `id`, `ts` (UTC ISO), `caller`, `tool`, `risk`
- `args_json`: redacted with `ghost.log.redact` and capped at 4 KB
- `decision`, `reason`, `approved`, `ops_hash`
- `status` (`started`, `ok`, `error`, `denied`, `invalid`, `cancelled`)
- `verified`, `error`, `duration_ms`

`ghost audit --limit 20` prints the latest rows.

## 9. Tools (`tools/filesystem.py`)

| Tool | Tier | Arguments | Behaviour | Verify |
|---|---|---|---|---|
| `fs.list_dir` | R0 | `path`, `include_hidden=False`, `limit≤500` | Name, type, size and mtime of each entry; `truncated` flag | — |
| `fs.find_files` | R0 | `root`, `pattern` (fnmatch on name; no separators), `recursive=True`, `limit≤1000` | `os.walk` that never enters symlinks or junctions (checks `st_file_attributes` for a reparse point); each hit is re-checked in scope; honours cancel and deadline | — |
| `fs.file_info` | R0 | `path` | Size, times, type, symlink flag | — |
| `fs.read_text` | R1 | `path`, `max_bytes≤262144` | Decodes UTF-8 with `errors="replace"`; refuses files with NUL in the first 8 KB (binary); `truncated` flag | — |
| `fs.make_dir` | R2 | `path` (`write_new`), `parents=False` | Refuses if the path exists | Path is a directory |
| `fs.move` | R2 | `src` (`move_src`), `dst` (`write_new`, full target path) | See below | `src` gone; `dst` exists; same size (files) or same entry count (directories) |
| `fs.move_batch` | R2 | `moves: list[{src, dst}]`, 1 to 100 items | One approval for the whole list (hash-bound); runs in order; **stops at the first failure**; reports `done`, `failed` and `skipped`; no rollback | Per item, as `fs.move` |

### How `fs.move` works

- **No overwrite.** `dst` must not exist, and its parent must exist.
- **Same volume only.** A move across volumes returns an error: `cross-volume moves are not supported yet`.
- **On Windows** it uses `os.rename`, which fails if `dst` exists, so the no-overwrite check is atomic.
- **On Linux** it checks that `dst` doesn't exist, then renames. This leaves a time-of-check/time-of-use gap, recorded as a limitation; Linux is not this phase's verification target.

## 10. CLI

- **`ghost tools`** lists each tool's name, tier and description.
- **`ghost run-tool <name> '<json>'`** runs a tool through `Executor(caller="cli")` with `CliApprover`. It prints the `Observation` as JSON. Exit codes:
  - `0`: ok
  - `1`: tool error or failed verification
  - `2`: invalid configuration
  - `3`: denied
- **`ghost audit [--limit N]`** prints the latest audit rows.

## 11. Tests (all must pass on Windows; none touch real user folders)

### Path security (`tests/test_paths.py`, adversarial)

Each of these must be **denied**:

- `..` traversal out of the root, an absolute path outside, and `~` outside;
- a prefix twin: root `docs`, target `docs-evil`;
- a symlink inside the root pointing outside (skipped if creating symlinks isn't permitted);
- **a junction inside the root pointing outside** (created with `_winapi.CreateJunction`; Windows only);
- `a.txt:hidden` and `a.txt::$DATA`;
- `CON`, `nul.txt`, `COM1.log` and `con .txt`;
- `\\server\share\x`, `//server/share/x`, `\\?\C:\x` and `\\.\PhysicalDrive0`;
- `PROGRA~1` and a trailing-dot component `secret.`;
- the project directory and `data_dir` placed inside a root;
- `.ssh/` and `.env` inside a root;
- a relative path.

Each of these must be **allowed**:

- a case-variant of the root (Windows);
- a path that doesn't exist yet inside the root;
- the root itself (read).

### Policy

Table-driven cases covering every rule in §5.

### Executor

- **One audit row per outcome:** for each status in §7, assert there is exactly one row with that status.
- **Fail closed:** make the audit insert fail and assert that the tool did not run.
- **Hash binding:** an approver that returns a grant for a different hash leads to deny, and the files are untouched.
- **Timeout:** an approver timeout leads to deny.
- **Validation:** extra fields or wrong types return an error observation, with no exception.
- **Cancellation:** cancelling `move_batch` stops after the current item, and `done`/`skipped` are reported correctly.

### Tools

- Every tool works on `tmp_path` trees.
- `fs.move` refuses when `dst` exists and leaves `src` intact.
- `fs.move` refuses to move the root itself.
- `fs.read_text` respects the size cap and refuses binary files.
- `fs.find_files` doesn't descend into a junction.

### Registry

Every path-like field is an `FsPath`, and every R2+ tool has `verify`.

### CLI

`run-tool` with a non-TTY stdin denies an R2 tool, and the exit code is 3.

## 12. Docs (part of done)

- **PROJECT_BRAIN:** update the current state and the log. Mark Phase 0 ✅ (committed as `8a29e5c`).
- **ROADMAP:** set 1a to *implemented, awaiting review*.
- **DECISIONS:** add the decisions below (D11–D14) as the developer implements them.
- **LEARNING_GUIDE:**
  - Part 2 (concepts): the choke point, scope checks that happen after resolution, TOCTOU, approval binding, fail-closed audit, cooperative cancellation.
  - Part 3 (files): every new file.
  - Part 5 (interview Q&A): "how do you stop a hijacked LLM from reading `~/.ssh`?", "why not a thread timeout?", "what's a junction and why does it matter?"
- **README:** document `run-tool`, `tools` and `audit`.

## 13. Decisions for the owner to approve

The developer records each of these in DECISIONS.md.

| # | Decision | Alternative rejected |
|---|---|---|
| D11 | Timeouts are **cooperative** (checked between units of work), not preemptive | A thread with a timeout: the operation keeps running after we report failure |
| D12 | **Audit before act:** if the audit row can't be written, a mutating tool doesn't run | Best-effort logging |
| D13 | **Moves are same-volume only, with no overwrite.** Cross-volume moves (copy, verify, then remove the source) come later | Using `shutil.move` now: its semantics are surprising (it moves *into* an existing directory) and it silently copies across volumes |
| D14 | **Non-TTY stdin denies every approval; there's no `--yes` flag** | An auto-approve flag: one flag away from an agent approving itself |

Also: the conservative 8.3 rule (§4.1) refuses legitimate names that contain `~<digit>`. I'm accepting that false positive for now.

## 14. Known limitations (to be documented, not fixed in 1a)

- On Linux, the no-overwrite rename has a time-of-check/time-of-use gap (§9).
- Hard links can't be detected. A hard link inside a root that points to a file outside it is readable; the user would have had to create it.
- There is no undo command yet. The audit log has the `src → dst` pairs needed to reverse a move by hand.
- A failed batch is not rolled back: it stops at the first failure.
