# Phase 1b owner acceptance: Notepad (manual)

This is the manual half of the Phase 1b acceptance (plan §8). The automated half
(`uv run pytest -m desktop`) already drives a Ghost-owned window. Here you run the same tools
against **Notepad** from a **real console**, because the approval prompt only accepts a real
console (decision D14, now enforced with `GetConsoleMode`).

**What this proves:** the edit box is found through UI Automation, typed into and read back; a
screenshot has the physical resolution; and the safety rules hold on a real app.

**Before you start**

- **Phase 3 change:** input into any app now needs the app on the allow-list. Put
  `GHOST_DESKTOP_APPS=["notepad"]` in `.env` (process name, no path; Windows 11's Notepad runs
  as `notepad`). Without it steps 3 and the `set_value` experiment are denied with
  "input is allowed only in apps listed in GHOST_DESKTOP_APPS". Reading (steps 1, 2 and 4) still
  works for you without it.
- Use Windows PowerShell 7 (`pwsh`) or Windows Terminal, from the repo root. In Windows
  PowerShell 5.1 the JSON quotes need escaping: write `'{\"window\":\"w:123\"}'`.
- Open **Notepad** with an empty document: a new file, nothing you care about. Leave it open and
  visible. Do not open anything else you care about next to it: a screenshot captures what is on
  the screen.
- Ghost will bring Notepad to the front when it types. Don't touch the keyboard or mouse during a
  `type_text` run (about a second): any keystroke you make goes to whatever has focus.
- Every command prints one JSON `Observation`. `ok`, `status`, `verified` and `error` are the
  fields to read. Exit codes: 0 ok, 1 error or failed verification, 2 bad config, 3 denied.
- Every run is recorded: `uv run ghost audit`.

## 1. Find Notepad

```powershell
uv run ghost run-tool desktop.list_windows '{}'
```

**Expect:** `ok: true`. One entry has `process_name: "Notepad"` and a title like
`Untitled - Notepad`. Copy its `ref` (for example `w:1234567`) into the next commands.
Windows of password managers, if any are open, appear only as `{"ref", "process_name", "hidden": true}`.

## 2. Read Notepad's UI tree

```powershell
uv run ghost run-tool desktop.ui_tree '{"window":"w:1234567","max_depth":8,"max_nodes":500}'
```

**Expect:** `ok: true` and a flat `nodes` list (each with `depth`, `ref`, `control_type`, `name`,
`rect`, `patterns`, `value`). Find the document: usually `control_type` `Edit` or `Document`,
`enabled: true`, `focusable: true`, with `value` or `text` in `patterns`. Copy its `ref` (it looks
like `e:1234567:42.1234567.3.-2147483647.…`).
If `truncated` is `true` and you can't find it, raise `max_nodes` (the cap is 500) or look
deeper in the list.

## 3. Type into the document

```powershell
uv run ghost run-tool desktop.type_text '{"element":"e:1234567:42.…","text":"Hello from Ghost"}'
```

**Expect the prompt** (on stderr) before anything is typed:

```
Approval required: desktop.type_text (R2)
  type 'Hello from Ghost' (literal text, 32 characters at a time) into Notepad (pid …) window 'Untitled - Notepad' > Edit '…' id='…' rect=(…) owner=Notepad (pid …) [e:…]
Approve? [y/N] (auto-deny in 120s):
```

Check that the line names Notepad, the element and the full text. Answer `y`.

**Expect:** Notepad comes to the front, "Hello from Ghost" appears in the document, and the output
is `ok: true`, `data.typed: 16`, `verified: true`.
If Notepad's document does not expose a readable value, `verified` is `null` instead of `true`
(Ghost says "not checked" rather than guessing). Report which one you got.

If instead you see `could not give the target element keyboard focus; nothing was typed`,
Windows refused to move the foreground to Notepad (the known foreground-rule limit, plan §13).
Nothing was typed. **There is no workaround inside this check**: clicking on Notepad yourself
doesn't help, because answering `y` in the console puts the console back in the foreground. Report
that it happened; that is a real finding about the limit, not a mistake in your steps.
As a separate experiment (not the acceptance check), if the document's `patterns` in step 2
include `value`, `desktop.set_value` with the same `element` and `text` needs no focus at all:

```powershell
uv run ghost run-tool desktop.set_value '{"element":"e:1234567:42.…","text":"Hello from Ghost"}'
```

Report whether that worked (`verified: true`), and then continue with step 4.

## 4. Read the text back

```powershell
uv run ghost run-tool desktop.ui_tree '{"window":"w:1234567","max_depth":8,"max_nodes":500}'
```

**Expect:** the document node's `value` is `Hello from Ghost`. (Values are capped at 200
characters.) `ok: true`.

## 5. Screenshot

```powershell
uv run ghost run-tool desktop.screenshot '{}'
```

**Expect:** `ok: true`, `data.width: 1920`, `data.height: 1080` (your physical resolution at
125% scaling), `local_only: true`, and `data.path` under `data\screenshots\`. Open the PNG: it
should show the whole screen sharply, with Notepad and the text in it. (It also shows whatever
else was on screen, which is why these files never leave this machine and only the newest 50 are
kept.)

## 6. The safety rules, on the real desktop

Run these from the same console. **None of them should type or click anything.**

| Command | Expect |
|---|---|
| `uv run ghost run-tool desktop.focus_window '{"window":"<ref of this console's window>"}'` (find it in the `list_windows` output; it is the Terminal or PowerShell window you are typing in) | exit 3, `status: "denied"`, no prompt. The reason names the terminal |
| Answer `n` (or press Enter) to a `desktop.type_text` prompt | exit 3, `status: "denied"`, nothing typed |
| The step 3 command again, with the **real document ref from step 2** (Notepad still open), but with stdin redirected from the `NUL` device: `cmd /c "uv run ghost run-tool desktop.type_text ^"{\"element\":\"<ref from step 2>\",\"text\":\"x\"}^" < NUL"` | exit 3, `denied: stdin is not a terminal, so approval cannot be given`, no prompt, nothing typed. This closes the carry-over from Phase 1a. (A made-up ref would be denied earlier, as "not found", and would prove nothing about the console check) |
| The step 3 command once more **after closing Notepad** (same ref) | `denied: element: window not found` (or `element not found`), exit 3 |

(If the `cmd /c` quoting is awkward, skip row 3: it is covered by an automated test. The point is
that redirected stdin never reaches the prompt. Run row 3 before row 4, since row 4 closes Notepad.)

## 7. Report back

Tell the orchestrator, for each step, whether it matched. In particular:

- Step 3: `verified` was `true` or `null`? Did Windows refuse the focus?
- Step 5: the width and height.
- Step 6: all four rows matched?
- `uv run ghost audit` shows a row for every command above, with `approved=1` only for the one
  you said `y` to.

Clean up: close Notepad without saving. Delete screenshots you don't want from `data\screenshots\`.
