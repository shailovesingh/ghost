# Phase 5 review: Ghost can look at a window (D42-D45)

## Round 1 (2026-12-22)

**Verdict: CHANGES REQUIRED** (2 MAJOR, 6 MINOR, 2 NIT)

Reviewed: `git diff main` on `phase-5` (working tree, uncommitted) plus the five untracked files, read in full: `src/ghost/tools/desktop/perception.py`, `tests/test_perception.py`, `tests/test_vision_tools.py`, `tests/test_vision_live.py` and `tests/helpers/vision_window.py`. I checked them against `docs/plans/phase-5.md` (§2 pre-check results included), CLAUDE.md, D21/D22/D29/D42-D45, and the surrounding code: executor `_request`/`_commit`/`_run`, `security/policy.decide`, `security/desktop` read rules, and the Windows adapter's `ui_tree`, `_info` and `rect`.

### What I ran

| What | Result |
|---|---|
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 112 files already formatted |
| `uv run pytest -q` (one process) | **1978 passed, 1 skipped**, 566 deselected (167 s). Matches the report |
| `uv run pytest -m desktop -q` | **31 passed, 1 skipped** (22 s). Matches the report |
| `-m browser`, split into 3 parallel parts | live + guard: 106 passed; probe: 421 passed, 4 skipped; the unit files hold no browser-marked tests. **Total 527 passed, 4 skipped.** Matches the report. The test that failed for you under load (`test_frames_made_with_a_full_call_stack_...`) passed here |
| `--collect-only` on the two new unit files | 142 tests (69 + 73), as the LEARNING_GUIDE says |
| Probes: scratch pytest files on `tests/fake_desktop.py` + `FakeVision` (the real executor), outside the repo, deleted afterwards | A112, A113, A115, A116, A117 reproduced (output below) |
| Timing probe: real adapter on the Ghost-owned `helpers/vision_window.py` (D19) | `stacking` 1 ms; `ui_tree` of 17 nodes 41-109 ms (2.5-6 ms a node); `grab` 6-28 ms (A114) |

Not run: `-m vision` and `-m llm` (D25), Linux, a real multi-monitor or mixed-DPI setup.

### Things that held

- **Off means off (D42).** With `GHOST_VISION` unset, `decide` denies before any target lookup, for `cli`, `test` and `agent`. The executor drops a vision function it was given (`self._vision = vision if settings.vision else None`). The tool's own `_vision_of(ctx)` is a second lock and runs before `_capture`, so no stacking or grab happens. The tools are not offered, and the system-prompt rule is absent.
- **Always asked, never batched.** The `uploads_image` rule sits after the target checks and before the "a person may read R1" rule. It returns ASK with egress for every caller, and nothing earlier can return ALLOW for these tools (the only earlier ALLOW is for browser R1). `single_operation=True`, so the prompt says "Approve?", not "Approve all N".
- **The approval hash covers the host/model line.** You asked about this. `_request` appends `the picture will be sent to <host> (vision model '<model>')` to `ops` *before* `make_request`, which hashes every line in `ops`. `_commit` rebuilds the request with the same `_request` and compares hashes. So the owner's `y` is bound to the window identity line, the question or description, the mask note, the host and the model. Putting the line in `_request` instead of `describe` is fine, because it is still inside the hashed list. A question with `\n` is shown escaped (`!r`), and control characters are refused at validation.
- **Identity binding.** `_capture` starts with `_recheck`. A window renamed between the prompt and the run is refused, and nothing is grabbed (tested).
- **Strict Set-of-Mark.** The `parse_mark` regex is ASCII-only and uses `fullmatch`. `e:1:99`, `999`, `<think>2</think>2`, full-width and Arabic-Indic digits, `012` and `+12` all give "no clear answer". The number table is a local dict that never appears in the result. The returned view drops `value`. Acting on the element is a separate `desktop.click`, which is asked again and shows the element's identity line (tested).
- **Picture bytes.** The bytes saved are the bytes sent (same `png` object, tested). The audit `reason` holds `sha256`, dimensions and size, and never base64 (tested). File names match `_SHOT_NAME`, so pruning keeps 50.
- **D29.** The flag is set before the tool runs, so a failed send also counts (tested for both tools).
- **D45.** `perception.py` is the only Pillow import, and `src/` contains no `Image.open` or `truetype` (my grep, plus the source-scan test). `load_default(size=14)` uses Pillow's embedded font bytes. `apply_mask` checks the length before `frombytes`.
- **`LLM.describe`.** It uses the same client (no redirects, key from settings only). There are no tools. Only the text parts go through `redact`. Only `picture_bytes` is logged. `reasoning_format: hidden` is sent. 404 gives `not_found` with a message naming `GHOST_VISION_MODEL`. The error kinds are the existing ones. All of this is tested with a fake HTTP transport.
- **Masking geometry.** `keep_mask` is checked against a pixel-by-pixel reference on 300 random stacks. pid 0 counts as foreign, and a target pid of 0 keeps nothing. Off-screen and off-monitor parts are black. Both `window.rect` and `StackEntry.rect` come from the same `_Win32.rect` (DWM extended frame bounds), so the two lists agree. The live test confirms that grabbed pixels match the UIA rectangles at 125%. The 500-node cap fails closed by asking for 501.

---

### A112 [MAJOR] Password masking fails open for a field more than 16 levels deep
- **Where:** `src/ghost/tools/desktop/tools.py` (`TREE_DEPTH = 16`, and the `adapter.ui_tree(wref, TREE_DEPTH, ...)` call in `_capture`); `src/ghost/tools/desktop/windows.py:537` (`if depth < max_depth:` stops descending without telling anyone).
- **Problem:** The node cap fails closed: Ghost asks for `TREE_NODES + 1` and refuses on 501. The depth cap is a second limit, and it is silent. Elements below depth 16 are never read, so a password field down there is not in `nodes`, not in `password_rects`, and its pixels are sent. That contradicts the refusal message ("Ghost cannot check it for password fields, so it will not send a picture of it") and the claim in ARCHITECTURE and LEARNING_GUIDE that password fields are blacked out. Chromium, Electron, WebView2 and XAML trees often go deeper than 16 levels while staying under 500 nodes (a login screen, for example).
- **Evidence:** I ran a probe with a `FakeAdapter` subclass whose `ui_tree` respects `max_depth` exactly as `WindowsAdapter.ui_tree` does. It had an `is_password=True` Edit at depth 17 inside `w:1`. `desktop.describe` (cli) returned ok, and the pixel inside the field was `(180, 50, 99)` = `pixel(150, 420)`, the screen's own colour, not black. No existing test catches this, because `tests/fake_desktop.py: ui_tree` ignores `max_depth` altogether, so the fake does not behave like the real adapter.
- **Recommendation:** Use the same trick as the node cap. Walk with `TREE_DEPTH + 1` and refuse if any returned node has `depth > TREE_DEPTH` ("the window's UI tree is deeper than 16 levels: Ghost cannot check it for password fields"). The other option is to drop the depth limit for this walk and rely on the 500-node cap alone. Make `FakeAdapter.ui_tree` respect `max_depth` (filter on `e.depth <= max_depth`) and add a test with a password field at depth 17: the call must be refused and nothing sent.
- **Why it matters:** A limit you have stopped counting at is a hole in a fail-closed rule. Every cap on a security check has to fail the same way.

### A113 [MAJOR] Every window of the target's process is kept, but the prompt the owner approves says other windows and the taskbar are blacked out
- **Where:** `src/ghost/tools/desktop/tools.py: _own_windows` (keeps every same-pid window that `_readable` allows); `_MASK_NOTE`, which goes into the hashed prompt.
- **Problem:** The plan's rule is "the window on top belongs to the **target's process**", and it explains that this "covers the window itself and its own menus, tooltips and dialogs". The code implements the rule literally. But many programs run all their top-level windows in one process:
  - Word, Excel, Chrome and Edge: every document or browser window, including a private-browsing window;
  - Windows 11 Notepad: every Notepad window;
  - `explorer.exe`: every File Explorer window, plus the taskbar (`Shell_TrayWnd`), its thumbnail previews of other apps and the desktop.

  A second document lying over the approved one is uploaded. For a File Explorer target (person at the CLI; the agent cannot read Explorer), the taskbar and its live thumbnails are uploaded. Meanwhile the prompt the owner says `y` to reads: "other windows, the taskbar, notifications and password fields are blacked out; only this application is in the picture". In these cases the first half is false, so the approval does not cover what is sent.
- **Evidence:** I ran a probe with `w:2`, "Other secret doc", in the same process (`notes`, pid 100), lying over `w:1`, with the agent as caller. The call returned ok, and pixel (450, 300) of the sent PNG was `pixel(550, 400)`, i.e. the other document's own pixels. The prompt printed by the same probe:
  ```
  send a picture of 'notes' (pid 100) window 'Untitled - Notes' [w:1]
    (other windows, the taskbar, notifications and password fields are blacked out; only this application is in the picture)
  ```
  The unit table in plan §8 has "two windows of the target's process". It is only tested as the target's own pop-up (`test_two_windows_of_the_target_with_a_foreign_one_between_them`). An unrelated second top-level window of the same process is never tested.
- **Your concern 2: confirmed.** The narrower reading matches the plan's own wording, the prompt and the acceptance line "only the chosen app is in the picture". It is also feasible, in about 15 lines:
  1. Add `owner: str | None` to `StackEntry`, filled from `GetWindow(hwnd, GW_OWNER)` in `stacking()`.
  2. In `_own_windows`, keep a same-process window only if its owner chain reaches the target (bounded, say 8 steps: dialogs, Office panes, Chromium and XAML pop-ups, most tooltips), or if its class is the unowned Win32 menu `#32768`. Mark everything else pid 0, as the generic-host branch already does.

  This drops the taskbar and other document windows automatically. Tests: an unowned captioned same-process window is black, an owned dialog is kept, and the live menu test still passes.

  If the owner prefers the current behaviour, the other fix is to change `_MASK_NOTE`, D43 and the docs to say "other windows of this same program are not blacked out". That weakens the acceptance line, so it is the owner's decision.
- **Why it matters:** The approval prompt is the contract. If it says something is hidden and it isn't, the owner's `y` was given for something else.

### A114 [MINOR] The first window list is taken before the UI tree walk, so the check-to-grab gap is the walk's length, not the grab's
- **Where:** `src/ghost/tools/desktop/tools.py: _capture`: `before = adapter.stacking()`, then the UI walk of up to 500 nodes, then `grab`, then `after`.
- **Problem (your concern 1): the reasoning is right.** Suppose a window of another process appears after `before`, is on screen during `grab`, and is gone before `after`. It is in neither list, so its pixels are kept as the target's. Plan §3 says "list, grab, list again". The code puts the walk inside that bracket.
- **Evidence:** On the Ghost-owned eval window, `stacking` took 1 ms, `grab` 6-28 ms, and the walk 41-109 ms for 17 nodes (2.5-6 ms a node, with an `OpenProcess` per node). So a 500-node window gives a gap of roughly 1-3 s instead of about 30 ms. Transient foreign surfaces fit inside a second or two: a volume or brightness flyout, another app's tooltip or autocomplete pop-up, a toast the owner dismisses.
- **Recommendation:** Keep `before` where it is, because `_own_windows` and the walk need it. Its age even helps: a window that closed before `before` has finished its close animation by the time of the grab. Add `just_before = adapter.stacking()` immediately before `grab`, and accept only when `just_before == before` and `after == before`. That costs about 1 ms and narrows the bracket by two orders of magnitude. Add a fake-adapter test where a window exists only for the third `stacking()` call: it must cause a retry.
- **Residual, worth one line under the D43 limits:** no window list sees the compositor's own timing. DWM keeps drawing a window for about 200 ms after it is hidden (fade-out), and may not yet show one that was just mapped. So a window closed a moment before the list can still be faintly in the grab.
- **Why it matters:** A "check, act, check again" guard only protects what happens between the two checks, so keep that interval as short as the action itself.

### A115 [MINOR] Content of another process drawn inside the target is uploaded although the read rules hide it as text
- **Where:** `src/ghost/tools/desktop/tools.py: _capture` (`blackout` holds only `password_rects(nodes)`); compare `_element_view` and the `readable` filter that `desktop.find` passes to `candidates`.
- **Problem (your concern 3): a real path.** `EnumWindows` lists only top-level windows. Child windows of another process inside the target's rectangle are invisible to `keep_mask`, so their pixels are kept. Examples:
  - WebView2 (`msedgewebview2`) inside new Outlook and Teams;
  - a UWP app inside `ApplicationFrameHost`;
  - `SetParent`, or an embedded control.

  The text path treats exactly these as separate owners (`check_target`: "Both processes are checked"). `ui_tree` hides an element of an unlisted process from the agent, and an element of a credential UI from everyone. `find` also refuses to number such an element, yet its pixels are in the same picture.
- **Evidence:** Two probes:
  - A `KeePassXC` element (credential UI, "hidden from everyone") inside `w:1`, as a person (cli): the pixel at its centre was the screen's colour, not black.
  - A `vault` element (not listed) inside `w:1`, as the agent: the pixel was kept. Meanwhile the developer's own `test_find_refuses_an_element_of_a_process_the_agent_may_not_read` shows that `find` will not number it.

  Exposure today is low: real credential prompts (CredentialUIBroker, consent, KeePass) are top-level windows, so they are masked as foreign.
- **Recommendation:** Black out the rectangle of every walked node that `read_denial` refuses for this caller (the predicate `find` already uses). Then the picture follows the same rules as the text. The trade-off for the owner: for the agent, WebView2 content would be black unless `msedgewebview2` is listed. Also document the residual: a cross-process child that UI Automation does not expose at all is still kept.
- **Why it matters:** When the same data is reachable through two channels, a rule enforced on only one of them is a bypass waiting for a use case.

### A116 [MINOR] A picture that was sent but whose request then failed leaves no hash in the audit
- **Where:** `src/ghost/tools/desktop/tools.py: _ask_vision` raises `ToolError` without the picture's facts; the executor copies `notice` into `reason` only on success.
- **Problem:** A `timeout`, a 5xx, or a `rate_limit` after the SDK's retries happens after the PNG was uploaded, possibly several times (one upload per retry). The audit row for that call has no `sha256`. Plan §3 says "the audit records the picture's SHA-256", and the file in `data/screenshots` can then only be matched to the call by its timestamp.
- **Evidence:** I ran a probe with `FakeVision(LLMError("timeout", ...))`. The vision function was called once and one file was saved. The audit row was `{'status': 'error', 'reason': 'a picture goes to the vision model: always asked', 'error': 'the vision request failed (timeout): ...'}`, with no `sha256` anywhere.
- **Recommendation:** Put `_picture_notice(info)` into the `ToolError` message raised by `_ask_vision`, which goes into the audit `error`. Alternatively, raise it with `data={"image": info, "notice": ...}` and have `_fail` record a `notice` too. Test: a failed send still audits the hash.
- **Why it matters:** The audit exists for the cases that went wrong. "What left the machine" has to be recorded whether or not an answer came back.

### A117 [MINOR] A picture that is entirely black is still sent
- **Where:** `src/ghost/tools/desktop/tools.py: _describe_picture`, `_capture` (no check that anything was kept).
- **Problem:** If the target is fully covered by another process's window (an always-on-top overlay, a full-screen app or a game bar), `keep` is empty. Ghost still spends the owner's approval and one of the free tier's 100 requests a day on a black PNG. The vision model then answers about a "black/empty window", and the agent may act on that answer.
- **Evidence:** I ran a probe with a full-screen `overlay` window (pid 200) above `w:1`. The call returned ok, the vision function was called once, and `set(img.tobytes()) == {0}`.
- **Recommendation:** After masking, if the kept area minus `blackout` is empty (or under a small fraction of the window), refuse with "nothing of the window is visible (another program covers it); nothing was sent". `visible_fraction(window.rect, keep, blackout)` already computes this.
- **Why it matters:** Failing loudly and early is better than sending data whose answer is guaranteed to mislead.

### A118 [MINOR] Docs: the "fixed 2048 tokens" claim contradicts the measurement, and the D43 limits understate what is kept
- **Where:** `docs/DECISIONS.md` (Accepted limits of Phase 5); `docs/PROJECT_BRAIN.md` (Known limitations (Phase 5): "a picture costs a fixed 2048 tokens"; "Overlays drawn inside the target's own process (... a tool-tip window of the same process that the read rules allow) are kept").
- **Problem:** Plan §2 measured that "Token cost is not a fixed 2048" (about 830 to 1,840 depending on the picture). The two docs repeat the pre-measurement number, which the owner may quote. The limitation line suggests that only tooltip-like overlays of the same process are kept, but today any readable window of that process is kept (A113).
- **Recommendation:** Replace the token claim with the measured range ("depends on the picture; 830-1,840 prompt tokens measured"). After A113, A114 and A115, update the Phase 5 limits:
  - which same-process windows are kept;
  - the compositor-timing residual;
  - a cross-process child that UIA does not expose is kept.
- **Why it matters:** The owner will repeat these docs in interviews, so a number contradicted by our own measurement is a credibility trap.

### A119 [NIT] A target whose process id is unknown is reported as "not on any monitor"
- **Where:** `src/ghost/tools/desktop/tools.py: _capture`, `if window.pid == 0 or window.monitor is None: raise ToolError("the window is not on any monitor ...")`.
- **Problem / Recommendation:** The refusal is right, but the message is misleading for pid 0 (an elevated or vanished process). Give it its own message ("Ghost cannot tell which program owns this window; nothing was sent").
- **Why it matters:** Accurate refusal reasons save debugging time for the owner and for the agent.

### A120 [NIT] A failed `IsPassword` read counts as "not a password" in the masking path
- **Where:** `src/ghost/tools/desktop/windows.py: _info`, `is_password = bool(get(lambda: control.IsPassword, False))` (existing code, now used by masking).
- **Problem / Recommendation:** For text input, `False` on a COM error was a harmless default. For the picture it fails open for that one field. Consider having the picture path black out an `Edit` element whose `IsPassword` read raised (for example, the adapter reports `is_password=None`). This is low priority: a provider that raises on `IsPassword` but not on its other properties is rare.
- **Why it matters:** Defaults that are safe for one consumer of a value can be unsafe for another.

### Later (not findings)
- `reasoning_format: "hidden"` is a Groq extension. Another OpenAI-compatible provider may reject it with a 400, which breaks the "switching provider is an env change" promise. Send it only for the Groq host, or make it a setting, when another provider is first tried.
- A window that spans two monitors is black on the second one (the picture is clipped to the monitor under the window's centre). It is conservative and documented in ARCHITECTURE ("clipped to its monitor"). Grabbing the union of monitors can come with a later phase.
- A preview of the masked picture in the approval prompt fits naturally with the Phase 6 UI (a terminal can't show it).

### Answers to the orchestrator's three concerns
1. **Check-to-grab gap:** confirmed, reasoning correct. Worth fixing; the fix is cheap. Add an extra list right before `grab` instead of moving `before`, and document the compositor residual (A114, MINOR).
2. **Same-process windows:** confirmed. The narrower reading (owner chain to the target, plus the `#32768` menu class) is the better reading of the plan, and it is feasible. Raised as MAJOR because the hashed approval text promises it (A113). `explorer.exe` makes the case concrete: the taskbar is in the same process.
3. **Cross-process child windows:** confirmed as a real path, with low exposure today. The fix is to apply `read_denial` per walked node to the pixels as well (A115, MINOR), plus a documented residual.

### Summary for the owner
The design is sound and most of it holds under attack:
- one choke point;
- a second lock in the tool;
- every upload is asked for every caller;
- the hash covers the host and the model;
- strict number parsing;
- the saved bytes equal the sent bytes;
- Pillow is fenced in.

The two MAJOR findings are both about the picture holding more than it promises. A password field deep in the UI tree is not masked (A112), and other windows of the same program are kept, while the approval prompt says other windows are blacked out (A113). Both are small, local fixes in `_capture`/`_own_windows`, each with one or two tests.

## Round 2 (2026-12-22)

**Verdict: APPROVED** (0 BLOCKER, 0 MAJOR, 0 MINOR open; 1 new NIT)

Reviewed: the fix round in the same working tree. I read `_capture`, `_own_windows`, `_ask_vision`, `perception.password_rects`, `WindowsAdapter._info` / `stacking` / `owner_of`, the `StackEntry.owner` and `ElementInfo.password_unknown` fields, the new and changed tests in `tests/test_vision_tools.py` and `tests/test_perception.py`, the `FakeAdapter.ui_tree` change, and the Phase 5 text in DECISIONS, PROJECT_BRAIN and LEARNING_GUIDE.

### What I ran

| What | Result |
|---|---|
| `uv run ruff check .` / `ruff format --check .` | All checks passed / 113 files already formatted |
| `uv run pytest -q` (one process) | **1991 passed, 1 skipped**, 566 deselected (174 s). Matches the report |
| `uv run pytest -m desktop -q` | **31 passed, 1 skipped**. Matches |
| `-m browser` | Not re-run by me: round 1 changed only the desktop tools, the adapter, `perception.py`, tests and docs, not policy, executor or browser code. Your 6-part run (527 passed, 4 skipped) covers it |

### Previous findings

| ID | Status | Check |
|---|---|---|
| A112 [MAJOR] | **Fixed** | The walk asks for `TREE_DEPTH + 1` and refuses if any node has `depth > TREE_DEPTH`. That is correct against the real adapter: `ui_tree` appends a child of a depth-16 node, at depth 17, before it stops descending, so reaching the limit is always visible. The check runs on each `got`, so it covers the pop-up walks too (`test_a_deep_element_in_a_popup_is_refused_too`). `FakeAdapter.ui_tree` now honours `max_depth` like the real one. A field at depth 16 is still black, and one at 17 refuses the call (both tested). An owned-window stub at depth 17 also refuses: conservative, acceptable. |
| A113 [MAJOR] | **Fixed** | `belongs()` keeps a same-process window only if (a) its owner chain reaches the target within 8 steps, and every intermediate owner must be in the drawn list, or (b) it has no owner and its class is `#32768`. The read rules still apply on top, and the generic-host rule is unchanged. I traced the edge cases: a loop of owners keeps nothing (tested); an owner that is not drawn keeps nothing (tested); a pop-up owned by a sibling document goes up to the sibling, whose owner is `None`, so it is not kept; a foreign-process window owned by the target keeps its own pid, so it stays foreign. `GetWindow` has declared argtypes, and `owner` is part of the list comparison, so a change of owner causes a new try. The second-document probe from round 1 is now a test, for both callers. |
| A114 [MINOR] | **Fixed** | There are now three lists: `before` (still before the walk), one right before `grab`, and `after`. All must be equal, and the target must be in `after` with the same rect. `test_a_window_that_exists_only_for_the_list_before_the_grab_causes_a_new_try` counts 5 `stacking` calls and 1 grab. The compositor residual is documented in the code and in PROJECT_BRAIN. |
| A115 [MINOR] | **Fixed** | `blackout` now also holds the rect of every walked node that `read_denial` refuses for this caller, the same predicate as `find` and `ui_tree`. A credential-UI element is black for everyone, and an unlisted process is black for the agent only (tested). A node with an empty process name ("" after a failed `OpenProcess`) is black for the agent: that fails closed. If it is the target's own root element, the whole window goes black and the A117 check refuses the call. The WebView2 trade-off is documented as the orchestrator decided. |
| A116 [MINOR] | **Fixed** | `_ask_vision` adds `[picture sha256=... WxH N bytes]` to the `ToolError`. The LLM error text is capped at 300 characters and the executor does not truncate `error` below 2000, so the hash cannot be cut off. Tested: the hash of the saved file is in the observation and in the audit row. |
| A117 [MINOR] | **Fixed** | If `visible_fraction(window.rect, keep, blackout) == 0`, the call is refused before anything is encoded, saved or sent (tested). |
| A118 [MINOR] | **Fixed** | DECISIONS and PROJECT_BRAIN give the measured 830-1,840 tokens. D43's "Built so" line, the Known limitations and LEARNING_GUIDE 2.28 now describe the owner-chain rule, the three lists, the read-rule blackout, the depth limit, the compositor residual and the cross-process residual accurately. Two residuals are missing (A121). |
| A119 [NIT] | **Fixed** | A pid-0 target gets its own message (tested). |
| A120 [NIT] | **Fixed** | `_info` sets `password_unknown=True` when reading `IsPassword` raises, and `password_rects` then blacks out an `Edit`. The field is `exclude=True`, so `model_dump` and therefore every tool result are unchanged (tested). The flag is not lost on the path that matters, because masking uses the `ElementInfo` objects straight from the adapter, never a dump. Unchanged from before, and out of scope: `ui_tree` still shows the value of such an edit box, as it did before Phase 5. |

### The developer's three open points

1. **A dialog whose owner window is hidden is masked:** I agree, it is correct. "Not provably the target's" has to mean black. Some frameworks own every form by a hidden application window (older Delphi/VCL apps, for example). For them, the target's dialogs come out black: a usability cost, not a leak. It should be one line in the Known limitations (A121).
2. **An unowned `#32768` menu of a sibling window is kept:** I accept this as a documented residual. A Win32 pop-up menu exists only while someone is using a menu of that program, shows the program's own menu items, and is transient. Exposure is low, but not zero: a context menu can list recent files or spelling suggestions from the other document. It can be narrowed later (see Later). For now it belongs in the Known limitations (A121).
3. **Only `visible_fraction == 0` counts as "nothing visible":** I accept this. A117 was about a picture that is *guaranteed* black. Where to draw the line for "too little to be useful" is tuning, not security, and any number would be arbitrary without real-model data. Revisit it after the `-m vision` eval and the owner's acceptance if slivers turn out to mislead the agent.

### A121 [NIT] Two masking residuals are not in the Known limitations
- **Where:** `docs/PROJECT_BRAIN.md`, Known limitations (Phase 5), the A113 bullet.
- **Problem:** The bullet says an unowned `#32768` menu is kept. It does not say that the menu may belong to *another* window of the same program, nor that a dialog whose owner window is hidden is black.
- **Recommendation:** Add two short clauses: "an open Win32 menu of the same program is kept even if it was opened from another of its windows", and "a dialog owned by a hidden window (some frameworks own every window by a hidden application window) is black".
- **Why it matters:** A limitation is only honest if it lists what leaks as well as what breaks.

### Later (not findings)
- Tie a `#32768` menu to its window: `GetGUIThreadInfo(thread).hwndMenuOwner` names the window whose menu is open. Keep the menu only if that window is the target or is in its owner chain.
- A minimum visible fraction for A117, set from real-model results.
- Check during the owner's acceptance that Windows 11 Notepad's UI tree stays within 16 levels and 500 nodes, so the depth rule doesn't refuse the acceptance target. My expectation is that it does stay within both, but I did not inspect the owner's Notepad (D19).
- Carried over from round 1: `reasoning_format` is Groq-only; multi-monitor windows are black on the second monitor; a picture preview fits the Phase 6 UI.

### Summary for the owner
Every round-1 finding is fixed, with a test that fails if the fix is removed. The picture now holds only the target window, its own dialogs and pop-ups, and an open menu of the same program. Password fields at any depth Ghost accepts are black, and a tree too deep or too large to check is refused. Content that the read rules hide as text is black in the picture too. A picture that would be all black is never sent. A failed send still leaves the picture's hash in the audit. One NIT remains, two missing lines in the limitations, and it does not block. Next steps: the orchestrator's `ghost llm-check` and `-m vision` run (D25), then your acceptance.
