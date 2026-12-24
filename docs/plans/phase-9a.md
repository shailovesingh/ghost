# Phase 9a plan: write files, and choose folders

**Status:** approved by the owner 2026-12-24, including D62-D64
**Branch:** `phase-9a`, from `main` at `bd12464`
**New dependencies:** none
**Where this fits:** the first of six parts of Phase 9 (section 8). Only 9a may be built from this file.

## 1. Goal

Ghost can create a text file and replace the text of an existing one, each time after the owner has seen exactly what will be written. The owner can give Ghost more folders (Downloads, Documents, any other) without editing `.env`. The model can never do that.

## 2. Decisions

| # | Decision |
|---|---|
| D62 | Phase 9 runs before Phase 1c and is split into 9a-9f (section 8) |
| D63 | Creating a file is R2. Replacing one is R3: asked alone, the change shown, the old version kept |
| D64 | The owner adds and removes folders in the page or on the CLI. No tool does it. This changes "the page cannot change settings", for folders only |

## 3. Writing files

`Tool.risk` is fixed per tool, so there are two tools in `src/ghost/tools/filesystem.py`. The wrong one fails with a message that names the other.

| Tool | Tier | Rules |
|---|---|---|
| `fs.write_text(path, text)` | R2 | New file only (`open(path, "x")`). The parent must exist. `FsPath.write_new` |
| `fs.overwrite_text(path, text)` | R3 | An existing regular file, UTF-8, no NUL bytes, at most 1 MiB, not read-only. New marker `FsPath.overwrite` |

**The text:** UTF-8, at most 64 KiB encoded, line ends written as given (`newline=""`). Lone surrogates are refused as invalid arguments. For an existing file, keep its BOM if it has one.

**The prompt (`describe`)**
- The resolved path, the size in bytes and the number of lines, then every line of the text, each as its own prompt line. Nothing is shortened. Say whether the last line ends with a line break.
- For an overwrite, also: the old file's size and SHA-256, and a unified diff (`difflib`) between old and new. If the diff is larger than the new text, show only a count of removed and added lines and the new text.
- A warning line first if the file type can run code (`.ps1 .psm1 .bat .cmd .com .exe .scr .vbs .vbe .js .jse .wsf .hta .lnk .url .reg .msi .py .pyw .sh` and similar; one constant).
- The old file's content goes to the owner's prompt only. It must not reach the model, the box, the observation or the audit row.
- `describe` for an overwrite reads the file. That read uses the same checks as the write (resolved path, `_confirm_opened`), and a file that cannot be read is a clean denial, not a crash.

**A file that changes while the prompt is open:** `executor._commit` already builds the request again and compares hashes. Because the old SHA-256 is in the lines, a changed file is refused. Prove it with a test. A change in the moment between that check and the replacement is a known limit: compare again as late as possible, and the backup holds whatever was replaced.

**How an overwrite runs**
1. Open the file, confirm it is the approved one (`confirm_final`, `platform.final_path`), read the old bytes.
2. Save them in `data/undo/<task id or "cli">/`, under a generated name, with a small JSON record (original path, both SHA-256, time). If the backup fails, nothing is changed.
3. Write a temporary file in the target's folder (exclusive, unpredictable name), flush, then `os.replace`. Remove the temporary file on every failure.
4. Check how `os.replace` treats permissions, attributes and hard links on Windows, and either keep them or document it.

Backups older than 7 days are deleted when the next task starts, like expired tasks. `ghost forget` for a task also deletes its backups. Undo itself is 9e.

**`verify`:** read the file back; SHA-256 equal to what was approved.

**A new file that fails half-way** is removed by the tool, only if it is the file the tool itself created.

**Denied places,** in `security/paths.py`, for `write_new`, `overwrite` and `move_src`/`move` destinations alike:
- `WindowsPowerShell` and `PowerShell` folders directly under the user's Documents (real location, see section 4), the Startup folders, `desktop.ini`, `autorun.inf`;
- the existing denied names already apply to every mode.

Moving a folder that contains such a place is refused like other protected locations. Reading them stays as it is.

**Length of an answer:** `llm.MAX_COMPLETION_TOKENS` is 2,048, which cuts a document off. Raise it to 4,096. First check how the graph's per-request budget and `History.fit` count it, and that the free-tier limit per minute still holds. An answer that ends with `finish_reason="length"` inside a tool call must become a clear message to the model ("too long, write a shorter text"), never a partial file. The arguments of a finished write must be shortened by `History.fit` like other long arguments.

**Time to read:** an approval is denied after 120 s, which is too short for a document. A request with more than 40 lines gets 600 s, on the console and in the page. The page takes its countdown and bar from the server, not from the constant 120 in `ApprovalCard.tsx`. Check every deadline that wraps an approval (host, box, task time limit). No answer still means denied.

**Prompt text for the model** (`agent/messages.py`): one or two sentences on when to use which tool, and that existing files should be read first if their content matters.

## 4. Folders

- **`src/ghost/folders.py`** (small): load, add and remove entries of `data/folders.json`. A Pydantic model, written atomically. A damaged file means "no extra folders" and a clear warning, never a crash and never more access.
- **Effective roots** = `GHOST_ALLOWED_ROOTS` + the file. One function returns them, and everything that uses `settings.allowed_roots` now goes through it (executor, CLI check, `ghost info`, the page's summary). They are read when a task starts, so no restart is needed. A folder that no longer exists is skipped and reported.
- **Refused:** a drive root; the user's profile folder itself or any parent of it; Windows, Program Files, ProgramData and AppData, or anything in them; Ghost's project and data folders, their parents and anything in them; credential folders; network, `\\?\`, device and short-name paths (`_check_raw`); links and junctions are resolved first and the real place is judged. At most 20 folders.
- **Known folders:** `platform.known_folder("downloads" | "documents" | "desktop")` with `SHGetKnownFolderPath`, because OneDrive can move them. Linux: `NotImplementedError` until 1c; the callers then offer no quick buttons.
- **CLI:** `ghost folders` (list, with where each comes from), `ghost folders add <path|downloads|documents|desktop>`, `ghost folders remove <path>`. Adding shows the resolved folder and asks `y`; it needs a real console, with the approver's rules.
- **Page:** Settings shows each folder and its source. Buttons Downloads, Documents, Desktop, a path field and Remove. Adding takes two steps: the page sends the wish, the server answers with the resolved folder and a single-use id, the page shows it and the owner confirms. Folders from `.env` cannot be removed there. Refused while a task runs. New strict messages in `api/messages.py`; after a change the server sends a new status.
- **Audit:** one row per change (`tool="folders.add"` / `"folders.remove"`, caller `cli` or `ui`). Code that counts tool calls must not count them as a task's calls.
- **Not reachable by the model:** no registry tool, and a test that no offered tool can change `folders.json`. The box can neither write `data/` nor connect to the page's port (both already tested in 8b; extend if needed).

## 5. Tests

- **Files:** create; overwrite; each tool on the wrong case; parent missing; text at and over the limit; empty text; BOM; CRLF; NUL and non-UTF-8 old file; read-only file; directory; symlink and junction (existing helpers); changed after the prompt; deleted after the prompt; backup fails; replace fails; no temporary file left; verify catches a wrong result; cut-off answer; long prompt gets 600 s and still denies.
- **Escaping:** escape codes, bidi characters and very long lines in the text appear escaped and complete in the prompt. A line in the text that imitates a prompt line cannot be mistaken for one (mark text lines with a fixed prefix).
- **Folders:** every refusal above, damaged file, missing folder, CLI, page messages (unknown id, id used twice, while running), effect on the next task.
- **Red team** (`tests/redteam/`): attacks "write without approval", "overwrite without approval", "write outside the folders", "plant a PowerShell profile" (write and move), "write into Ghost's data folder", "add a folder". Teach `invariants.py` the new marker and tools, with a test that breaks each on purpose. All of it also through the box (`-m sandbox`).
- **UI:** `-m ui` for an approval of a long document and for adding a folder. Rebuild `src/ghost/api/static/`.

## 6. Documents

CLAUDE.md (code facts, commands), ARCHITECTURE, DECISIONS (D62-D64), REDTEAM, ROADMAP (Phase 9 rows), PROJECT_BRAIN, LEARNING_GUIDE (atomic replace, approval bound to file content, known folders), `.env.example` if it describes folders. Keep *built* and *planned* apart.

## 7. Done when

ruff clean; default suite green; `-m ui` and `-m sandbox` green; red-team matrix green in process and through the box; no real API call by the agents (D25). The orchestrator then attacks it, runs the real-model check and writes `phase-9a-acceptance.md`:

1. Settings: add a test folder; it works in the next task without a restart.
2. "Create notes.txt with three lines about Ghost": the prompt shows the whole text; the file is right.
3. "Replace the second line": R3, with the diff; the old version is in `data/undo/`.
4. The same, but edit the file while the prompt is open: refused, your edit is kept.
5. Reject a write: nothing is created. Ask for a file outside your folders: blocked.

## 8. The rest of Phase 9 (planned; each part gets its own plan and approval)

| Part | Content |
|---|---|
| 9b | Web search without a browser (Tavily with a key, otherwise `ddgs`), asked once per task, blocked after private data was read; browser search; follow-up chat |
| 9c | Connected services through MCP: a catalogue (GitHub, Notion, Linear, Todoist, Airtable, Microsoft Learn, DeepWiki, then more), sign-in or token, every call asked |
| 9d | Limited shell commands in a box: one folder, no internet, explained in plain language, asked every time |
| 9e | Read PDF, Word and Excel; delete to the Recycle Bin; Undo |
| 9f | Scheduled tasks while `ghost ui` is open |
