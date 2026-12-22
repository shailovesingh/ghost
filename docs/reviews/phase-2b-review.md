# Phase 2b review: a click goes where you approved (D38-D41)

## Round 1 (2026-12-22)

**Verdict: CHANGES REQUIRED** (2 MAJOR, 4 MINOR, 3 NIT)

Reviewed: `git diff HEAD` on `phase-2b` plus the four untracked files, against `docs/plans/phase-2b.md`, D26-D41, and A64, A68, A71, A73, A74, A78, A79 and A81 in `docs/reviews/phase-2-review.md`.

### What I ran

| What | Result |
|---|---|
| `uv run --no-sync ruff check .` | All checks passed |
| `uv run --no-sync ruff format --check .` | 105 files already formatted |
| Default suite, 4 parallel groups | `tests/test_browser_*.py` 441 passed; the rest 1318 passed, 1 skipped; the kill files 17 passed; `test_agent_isolation.py` 5 passed. **Total 1781 passed, 1 skipped** (matches the report) |
| `-m browser`, ids split into 6 files, run in parallel | 85 + 84 + 82 (2 skipped) + 82 (2 skipped) + 84 + 84 = **501 passed, 4 skipped** (matches the report) |
| Probes (scratch scripts on `tests/browser_lab.py`, local server only) | See the findings, and "Attacks that failed" below |
| Rule removal, 2 scratch copies | Re-lookup in `_is_main_frame` removed: **all 55 guard tests still pass** (A104). Isolated-world check in `_ask` removed: 3 unit tests fail (caught), but the real-browser "noise" test still passes (A105) |

Not run: `-m desktop` (only generic executor lines changed; it takes the owner's focus), real websites, a real Ctrl+C at a console, Linux.

### Attacks that failed (the guard held)

All on the lab, with the probe left out (a direct `page.click`), reading the server's log:

- Speculation rules `prefetch` and `prerender` of `evil.test`, and of a `shop.test` address that redirects to `evil.test`: no request reached evil. A click on the link was stopped.
- `history.back()` to a site that was allowed only for an earlier click: stopped. Playwright starts Chromium with `--disable-back-forward-cache`, so going back always makes a request the guard sees.
- `target=_top` links and forms, from a same-process frame and from a `srcdoc` frame: all three stopped.
- `location = evil` inside `beforeunload` and `pagehide`: no request.
- A78 (a label presses a button in a component that posts to evil) and A81 (the evil link itself): both stopped.
- `_ask` in a same-site frame that has its own process (shop > ads > shop, `--site-per-process`): the frame gets its own protocol session, finds the password value and answers about the right link. That is the right session.

**On the earlier findings:** A71, A73, A74 and A78 were already fixed in the probe in Phase 2. Now the guard also stops their effect (the NAV tests and my A78 probe). A81 is closed by D38: the page can no longer reach the probe, and the guard catches the effect even if the probe were fooled. A79 is gone with the token.

---

### A99 [MAJOR] The click's permission outlives the click: a page can use it during the next browser call, even one that is then denied
- Where: `src/ghost/executor.py:445-451` (`self.web.click_urls = decision.click_named` is set at commit and replaced only at the next browser commit). Docs: `docs/LEARNING_GUIDE.md:405` ("a denied or other call clears it") and `docs/PROJECT_BRAIN.md:80`.
- Problem: the guard reads `click_urls` whenever Playwright handles an event. A request that a page starts *after* the click has returned is held until Ghost's next Playwright call. That call is usually the next browser call's `prepare`: `resolve_web` asks the page through `session.element`, under the old permission. The permission is replaced only in `_commit`, so it survives:
  - the next call's `prepare`;
  - a call the policy denies;
  - a call the owner denies (its `prepare` already ran);
  - any number of non-browser calls in between.

  The plan says "for one click, until the next browser action". The developer's report and the LEARNING_GUIDE say a denied call clears it. It does not.
- Evidence: `probe_click.py`, run through the real executor and the real session on the lab. The page is on `shop.test` and has a `type=button` "Menu" inside `<form action=https://pay.test/take>`. Its onclick runs `setTimeout(() => location='https://pay.test/late?cart=42', 2500)`.
  1. The owner approves the click. The prompt says `inside a form that sends to: https://pay.test/take (POST)`. The click returns `ok`, and `click_urls` is `('https://pay.test/take',)`.
  2. The model thinks for 4 s. The request is held, and pay.test has nothing.
  3. The next `browser.click` is **denied** (`that reference is not on the page`).
  4. Result: `pay.test hits at the end: [('GET', '/late?cart=42')]` and the window is on `https://pay.test/late?cart=42`.

  A `browser.read` as the next call did not leak in my run, because its permission is cleared before it touches the page. That is luck of ordering, not design. `test_a_click_the_owner_denies_gives_no_permission` starts with an empty permission, so it cannot see this.
- Recommendation: make the permission last exactly as long as the click runs. In `_commit`, set `click_urls` right before `self._run(...)` and reset it to `()` in a `finally` right after (for `browser.*` tools). `_click` still reads it for the D41 notice inside the run.
  - Fix the two doc lines.
  - Add an executor-level guard test with the scenario above (a denied second call, and a non-browser call in between): the lab sees nothing for pay.test.
  - Add a unit test: `click_urls == ()` as soon as an approved click returns.
- Why it matters: a time-boxed permission must end with the action it was given for, not with the next action. Otherwise the gap belongs to whoever controls the page's timers.

### A100 [MAJOR] A held request that vanishes before Ghost answers closes the whole browser, which happens on ordinary pages
- Where: `src/ghost/tools/browser/session.py:270-295` (`_on_request`): any exception from `Fetch.continueRequest` or `Fetch.fulfillRequest` goes to `_break_guard`, which closes the browser.
- Problem: during a prompt, or while the model thinks, nobody answers paused requests. If Chromium cancels one in that time, Ghost's later answer fails with `Invalid InterceptionId`, and the guard treats that as its own failure. Ways a request gets cancelled:
  - the page started a newer navigation;
  - the iframe that made the request was removed;
  - the page called `window.stop()`.

  Same-process subframe documents are paused too (the pattern covers every Document request of the page target), so this happens on ordinary pages: ad and analytics frames that come and go, or a script that redirects twice. It breaks the plan's "ordinary links, forms ... work as before". A failed answer is never a leak: the request is gone, or it stays paused.
- Evidence: `probe_guard.py`, each run holding events for 1.5 s (a prompt), then pumping:

  | Page | Result |
  |---|---|
  | `location='/a'` then `location='/b'` 50 ms later (both same-site) | `Protocol error (Fetch.continueRequest): Invalid InterceptionId`, `alive: False`, window closed |
  | iframe `/f` added, removed 300 ms later | same |
  | `location='/a'` then `window.stop()` | same |

- Recommendation: keep the fail-closed path for failures in the *decision*: `_is_main_frame`, `allow`, a malformed event, and Ctrl+C anywhere.
  - Catch `PlaywrightError` around the two answering `send` calls themselves. Log it and return. Don't set `_guard_failed`, and don't close.
  - Add the three pages above as guard tests: the browser stays alive, the server sees no unapproved request, and a later `goto` works.
- Why it matters: fail closed should answer "I could not decide". An action that cannot be done any more is not a failure, and treating it as one turns a safety net into an outage.

### A101 [MINOR] A navigation held during the prompt is judged after the click's permission is set
- Where: `src/ghost/executor.py:446-451`, together with `tools.py:_click` (`before = session.take_navigation()`).
- Problem: the plan's table says "a page that moves by itself: only approved sites, also while a prompt is open". A request the page starts while the owner reads the click prompt is held, and decided at the first Playwright call of the click's run. By then `click_urls` already holds the sites the prompt named, so a page that moves by itself to the named site during the prompt is allowed. `take_navigation()` only empties the lists; it does not first handle the events that are waiting.
- Evidence: by reading. The mechanism is the one `test_a_site_approved_during_the_prompt_is_not_a_leak_for_other_sites` shows: rules changed during a hold apply to the held request. The site is one the owner just named, which is why this is MINOR.
- Recommendation: before the permission is set, make one protocol round trip so the waiting events are decided under the approved sites only. For example, a `session.drain()` that sends any cheap command on the guard session; the executor or `_click` calls it before `click_urls` is set. If that is too much for this phase, document it next to A99's fix.
- Why it matters: "for this click" should cover what the click causes, not what the page did while you were reading.

### A102 [MINOR] Acceptance step 2 expects something that cannot happen; step 4's "answer slowly" tests nothing
- Where: `docs/plans/phase-2b-acceptance.md:26` and `:51`.
- Problem:
  - Step 2: after the click to site B (allowed for that click only), "ask the model to click a link on site B that leads to a third site". Site B is not approved, so `resolve_web` → `current_page` denies every read or click there ("not on an approved site"). The owner will see a policy denial, not the guard's "Ghost stopped the page ..." text, and will report a mismatch.
  - Step 4b: the `setTimeout` is set inside the click handler, so it starts only after `y`, and waiting 10 s at the prompt changes nothing. The click's result is also not `denied`: the stop appears in the next tool result.
- Recommendation: in step 2, have the model `browser.open` site B (approve it) and then click a link to a third site. In step 4b, put the timer at page load (`setTimeout(..., 3000)` outside the handler) and answer slowly. Say that the stop shows up in the next result.
- Why it matters: an acceptance script with a wrong expected result produces false alarms, or teaches the owner to ignore mismatches.

### A103 [MINOR] Stops outside a click's own failure are not in the audit record, and `_go` drops earlier stops entirely
- Where: `src/ghost/tools/browser/tools.py:219` (`session.take_navigation()  # what happened before is not this step's`), `_with_stops`, and `_read`/`_fill`/`_click` (`before`).
- Problem: the plan says that after a stop, "the audit log records it". Only a stop that makes the tool fail (`_stop_error`) reaches the row's `error`. The others go only into `obs.data` (`stopped`, `stopped_note`), which the audit row does not store:
  - a page that moved by itself, reported by `read`, `fill` or the click's `before`;
  - a stop on an `open` that still reached its site.

  `_go` throws the earlier stops away completely, so neither the model nor the record ever hears about them. Only a `log.info` line on stderr remains.
- Recommendation: put stops into the record the same way as the D41 notice. For example, `_with_stops` also sets `data["notice"]` (or a `stopped_note` that `_run` appends to `call.reason`). In `_go`, report the earlier stops through `_with_stops` instead of discarding them.
- Why it matters: the audit log is what the owner reads after something odd happened, and a page that keeps trying to leave is exactly that.

### A104 [MINOR] The main-frame re-lookup in `_is_main_frame` has no test
- Where: `src/ghost/tools/browser/session.py:255-268` (the `Page.getFrameTree` re-lookup at line 262).
- Problem: an unknown frame id is checked against a fresh main-frame id, and only then filed as a subframe for good. If this branch broke, a main-frame request with a new id would be treated as a subframe and continued unchecked. No test notices.
- Evidence: scratch copy without lines 262-264. `pytest -m browser tests/test_browser_guard.py`: **55 passed**. The main frame id never changed in any test, so the branch never ran.
- Recommendation: add a unit test with a fake `_guard` whose `Page.getFrameTree` returns a new main id after a navigation. Check that a request from that id is stopped, and that a known subframe id is not looked up again. Also add a test that a missing or non-string `frameId` counts as main.
- Why it matters: a defensive branch nobody runs is one nobody will notice breaking.

### A105 [NIT] The real-browser "noise" test never sends the marker from the page
- Where: `tests/test_browser_probe.py:2328-2343`.
- Problem: the page's `setInterval` calls `console.debug(...)` through the global `console`, which the same script then replaces with a no-op object. After load the page sends nothing, so the test passes even with the isolated-world check removed (the unit tests do catch that).
- Recommendation: save `const d = console.debug.bind(console)` first and call `d('ghost-probe', fake)` in the interval. Replace the console afterwards if you like.
- Why it matters: an attack test that never attacks is reassurance, not evidence.

### A106 [NIT] A78 and A81 are not in the guard's trick table
- Where: `tests/test_browser_guard.py:120` (`NAV`).
- Problem: the plan's acceptance names A71, A73, A74, A78 and A81, but the table has A71, A73 and A74 only. My probe shows the guard does stop both: `stopped: ['https://evil.test/buy', 'https://evil.test/x81']`.
- Recommendation: add the A78 label → component POST page as a NAV entry. For A81, add the `_SWAP` page clicked on its evil link.
- Why it matters: the table is the proof of the acceptance line; it should list what the line lists.

### A107 [NIT] `_MAX_KEPT`'s comment promises a "more" count that does not exist
- Where: `src/ghost/tools/browser/session.py:236`.
- Problem: addresses after the 50th are silently dropped; nothing counts them.
- Recommendation: count them (`stopped_more: int`) or change the comment to "the rest are dropped".

### Later (not findings)
- **The guard's session is not watched.** If Chromium ever detached Ghost's guard session from the page target while the page lives on, interception would stop silently. I found no way to cause this: prerender, which swaps targets, does not reach the hostile site here. Listening for the session's detach event and treating it as `_break_guard` would make that fail closed too.
- **Fenced frames and `<object>` documents** count as frames (not guarded), which is consistent with plan §7.

### Strengths
- The design is right: the prediction stays as the owner's explanation, and a deterministic check sits where the effect becomes irreversible. Every attack I tried that moves the window was stopped before it left (speculation rules, history, `target=_top`, `beforeunload`, A78, A81).
- The tests ask the *server*, not the page, and each attack has a control that proves it is real. The lab (real HTTPS through Ghost's own proxy, 127.0.0.1 only) is a good reusable asset.
- D38 is a clean, smaller fix for a whole class of findings (A79, A81). The token, placeholders and `attachShadow` hook are gone, and the world check has adversarial unit tests.

### Recommendation to the owner
Two fixes before acceptance testing, both small:
- A99: end the click's permission when the click returns.
- A100: an answer to a request that is already gone must not close the browser. Without this fix, real sites will close Ghost's browser during prompts.

A101-A104 are worth doing in the same round. The NITs are optional.

---

## Round 2 (after fix round 1; 2026-12-22)

**Verdict: CHANGES REQUIRED** (1 new MAJOR: A108). A99-A107 are fixed.

### What I ran

| What | Result |
|---|---|
| `ruff check .` / `ruff format --check .` | All checks passed / 106 files already formatted |
| Default suite, 4 parallel groups | 458 + 1318 (1 skipped) + 17 + 5 = **1798 passed, 1 skipped** (matches the orchestrator) |
| `-m browser`, 517 ids in 6 parallel parts | 87 + 86 + 84 (2 skipped) + 84 (2 skipped) + 86 + 86 = **513 passed, 4 skipped** (matches) |
| Rule removal, 3 scratch copies | Without `self.web.drain()`: `test_what_the_page_started_during_the_prompt_is_decided_before_the_permission` fails. The real-browser A101 test still passes, because for a click the re-resolution in `_commit` already handles the waiting events. Without the `finally` that clears `click_urls`: 6 rule tests and the real A99 guard test fail. Without the A100 `except PlaywrightError`: the "two navigations" and "removed frame" cases fail; "window.stop" still passes (A110) |
| Probes (lab, 127.0.0.1 only) | Guard session detached, renderer crash, COOP+COEP isolation swap, the session's `close` event, error types, script submit after N ms on this branch and on `main` (sources from `git archive main`) |

Not run: `-m desktop` (the developer reports 23 passed, 1 skipped), real sites, a real console Ctrl+C, Linux.

### Round-1 findings

| ID | Status | Checked how |
|---|---|---|
| A99 | **Fixed** | `executor.py:445-459`: set right before `_run`, cleared in a `finally` (also on Ctrl+C). The real guard test is my round-1 scenario (denied next call, then a read: pay.test gets nothing). Rule removal fails 7 tests |
| A100 | **Fixed**, but the new `except` is too wide: see A108 | My three pages are now guard tests; the browser stays alive and the window still works |
| A101 | **Fixed** | `drain()` before `approved.update` and before the permission. Unit test plus a real-browser test |
| A102 | **Fixed** | Step 2 now expects "site B shown without text, `browser.open` needed"; step 4b puts the timer outside the handler and says the stop shows in the next result |
| A103 | **Fixed** | `_with_stops` and the click's notice go through `data["notice"]` into `call.reason`; `_go` and the denied click join the earlier stops |
| A104 | **Fixed** | `test_browser_session_units.py:350-385`: new main id, known subframe, unreadable id, failed lookup |
| A105 | **Fixed** | The page keeps `console.debug.bind(console)` before hiding it |
| A106 | **Fixed** | `label to component` (A78) and `poisoned built-ins` (A81) are in `NAV`, each with its control |
| A107 | **Fixed** | Comment says "the rest are dropped" |

### A108 [MAJOR] If Ghost's guard session dies, the guard fails open, and the new code throws away the two signals that would show it
- Where: `src/ghost/tools/browser/session.py:327-337` (`drain()` swallows any `PlaywrightError`); `:300-304` (`_on_request` swallows any `PlaywrightError` from the answer, including `TargetClosedError` of the guard session itself); `_start_guard` (`:239`) registers no `close` handler.
- Problem: the plan says "if the guard fails later, the pending navigation stays stopped and the browser is closed". If the guard's protocol session ends while the page lives on, Chromium stops pausing requests and every navigation goes straight out. Nothing in Ghost notices:
  - `alive` stays `True`;
  - `drain()` (which runs before every browser action, and is a perfect liveness check) logs at debug level and carries on;
  - an answer that fails because the session is gone counts as "the request was cancelled".
- Evidence (`r2probe.py`, lab):

  | Step | Result |
  |---|---|
  | A timer to evil is held, then `s._guard.detach()` | The held request was decided (stopped) by the detach round trip: nothing leaked |
  | `s.drain()` on the dead session | silent; `alive: True`, `guard_failed: False` |
  | `goto(shop/p)`, click the timer button | **`evil: [('GET', '/x')]`, window on `https://evil.test/x`**, `alive: True` |
  | Errors, by type | request gone: `Error: Protocol error (Fetch.continueRequest): Invalid InterceptionId.`; session gone: `TargetClosedError: Target page, context or browser has been closed` |
  | `s._guard.on("close", ...)`, then detach | the handler ran (`['close']`) |

  **Can a page cause it?** I found no way:
  - A renderer crash (`chrome://crash`) leaves Playwright refusing every call ("Page crashed"), so Ghost marks the window dead. No leak.
  - A COOP + COEP navigation (cross-origin isolated, a new browsing-context group) kept the session; the timer to evil was stopped.
  - Prerender, the one known target swap, does not happen here (round 1).

  So today only Ghost itself (or a future Chromium/Playwright change) ends the session. That is exactly the case fail-closed is for, and it is why this is MAJOR and not a security hole.
- Recommendation (small, no error-text matching; `TargetClosedError` is not even exported by `playwright.sync_api`):
  1. In `_start_guard`, `self._guard.on("close", ...)` sets `_guard_failed` and `_dead` and closes the context (best effort, skipped when `close()` is already running).
  2. `drain()`: a failed round trip calls `_break_guard(None)`. The guard session must answer a trivial question; if it cannot, it cannot be trusted.
  3. `_on_request`: after a `PlaywrightError` from the answer, make one liveness round trip on the guard session (`Page.getFrameTree`). If it succeeds, the request was merely gone (A100 stays fixed). If it fails, `_break_guard`.
  4. Tests:
     - Real browser: detach the guard session (as above); then `alive` is False, `goto` is refused, and the lab sees nothing.
     - Unit, with `_FakeGuard`: the answer fails and the liveness check fails, so the guard is broken; `drain` on a refusing guard breaks it.
- Remaining gap, to document: events are handled only while Ghost calls Playwright. A session that died while the model thinks is noticed at the next call, and until then navigations are not paused. No page is known to cause this.
- Why it matters: a guard that can disappear without anybody noticing is fail-open by construction. The cheapest liveness check is one you already make, if you stop ignoring its answer.

### A109 [MINOR] A click that leaves for another site while its result is read reports `error`, although the click ran (pre-existing)
- Where: `tools.py:_click` → `_page_data` → `session.read_text` (`_require_site`).
- Evidence (`r2submit.py`, real executor; the button submits its form to pay.test, which the prompt named, after N ms):

  | N | This branch | `main` |
  |---|---|---|
  | plain submit button | ok, 0.19 s | ok, 0.16 s |
  | 0 ms | **error** "the page is not on the site that was approved; nothing was read", 0.17 s; pay.test **got the POST** | same error, 3.20 s; POST sent |
  | 50 ms | ok, POST **stopped** (reported at the next call) | ok, POST sent |
  | 500 ms | ok, stopped | ok, POST sent |

  The 0 ms `error` is not new: `main` does the same (and slower). The page moves during the read, and `read_text` refuses.
- Problem: the model is told the click failed, so it may try it again. The owner is asked again (R3), but for a POST that already went.
- Recommendation: when `read_text` refuses because the page left the approved site, `_page_data` should answer as it does for a page on an unapproved site (site and address, no text), with `status: ok`. Not blocking, and it can be done with A108 or later.
- Why it matters: a wrong "failed" for a consequential action invites a duplicate of that action.

### A110 [NIT] The `window.stop` case of the A100 test does not exercise a vanished answer
- Where: `tests/test_browser_guard.py:664`.
- Evidence: it passes with the A100 `except` removed (the other two cases fail).
- Recommendation: drop it, or delay the `window.stop()` (e.g. 50 ms after `location='/a'`, as in my round-1 probe) so that the request is held when it is cancelled.

### The developer's and orchestrator's questions
1. **Is the unconditional drain justified?** Yes. It costs one round trip per browser action. For `open` and `follow_link` it is the only thing that decides held requests before `approved.update` widens the rules. For a click it is redundant today, but it keeps the ordering independent of how the policy happens to touch the page. Its failure must break the guard (A108).
2. **Is a `TargetClosedError` from the answer harmless?** No. It means the guard session is gone, not the request (A108). Tell them apart with a liveness round trip, not by error text.
3. **A short settle after the click?** D39 as approved says the click's permission ends "at the next browser action". A bounded settle inside the click's own run stays well inside that, so it does not need a new decision. It is still a trade-off the owner may want to see; PROJECT_BRAIN already frames it as his. If it is added, I agree with the orchestrator:
   - only when the prompt named a site that is not already approved (ordinary clicks pay nothing);
   - at most about 500 ms, pumped in small steps;
   - end it early once a main-frame request to a named address has been opened.

   Not a finding either way. **The `error` at 0 ms** is A109: pre-existing, not caused by the guard.

### Strengths of the fix round
- A99 is fixed in the right place (the executor, around `_run`, with a `finally`), with tests for failure, a stop and Ctrl+C, and the real attack as a guard test.
- A100 separates deciding from answering cleanly. The unit tests on a fake protocol session make each branch of `_on_request` checkable without a browser.
- The docs now state the click-permission behaviour and its measured cost accurately.

### Recommendation to the owner
One more small fix before acceptance:
- A108: make the guard fail closed when its own session dies (a `close` handler, a drain that breaks on failure, a liveness check after a failed answer).

No page is known to trigger it, so if the fix round budget is spent, accepting it as a documented limitation is a reasonable owner decision. A109 (pre-existing) and A110 can follow.

---

## Round 3 (after fix round 2; 2026-12-22)

**Verdict: APPROVED.** A108, A109 and A110 are fixed, and there are no new findings. The A108 gap that remains is documented; the owner should accept it knowingly (see below).

### What I ran

| What | Result |
|---|---|
| `ruff check .` / `ruff format --check .` | All checks passed / 106 files already formatted |
| Default suite, 4 parallel groups | 469 + 1318 (1 skipped) + 17 + 5 = **1809 passed, 1 skipped** (matches) |
| `-m browser`, 520 ids in 6 parallel parts | 85 (2 skipped) + 87 + 87 + 87 + 86 + 84 (2 skipped) = **516 passed, 4 skipped** (matches) |
| Rule removal, 3 scratch copies | Without the `close` handler: `test_the_guard_listens_for_the_end_of_its_session` and the real `test_the_guards_session_ending_closes_the_window_before_anything_leaves` fail. Without the liveness round trip after a failed answer: both cases of `test_an_answer_that_fails_because_the_guard_is_gone_closes_the_browser` fail. A failed answer that always breaks the guard (round-1 behaviour): **all three** A100 cases fail, including `window.stop` |

Not run: `-m desktop`, real sites, a real console Ctrl+C, Linux.

### Round-2 findings

| ID | Status | Checked how |
|---|---|---|
| A108 | **Fixed** (gap documented) | `session.py`: `on("close", _guard_closed)` breaks the guard unless Ghost itself is closing (`_closed`) or it is already broken. `drain()` breaks on any failure. A failed answer is followed by `Page.getFrameTree`: if that fails too, the guard breaks; otherwise "request gone" (A100 stays fixed). No error text is read. Real tests: a detach with the timer running, and a drain on a dead session with the close listener removed. My round-2 probe scenario is now a test that fails without the fix |
| A109 | **Fixed** | `tools.py:_page_data(ran=True)`, used only by `_click`. After a refused read it looks at the page again. If the page is on an approved site, it **re-raises** (so a refused password read stays an error). Otherwise it answers through `_elsewhere`. The click adds "The click ran ... do not click again to retry" |
| A110 | **Fixed** | `window.stop()` 50 ms after `location='/a'`; the case now fails with the rule removed |

### The orchestrator's questions

**1. Is the A108 gap acceptable, and can it be closed cheaply?**
- **The gap:** Ghost handles events only while it calls Playwright. A guard session that dies while the model thinks or the owner reads a prompt is noticed only at the next call. Until then Chromium pauses nothing, so the page's own timers can leave.
  - Every *Ghost* action is still protected: `drain()` runs in `_commit` before every browser action, fails on a dead session and breaks the guard before the tool runs. The close event is also handled at that same call.
  - The exposure is therefore limited to page-initiated navigations while Ghost is idle, after an event (the session dying with the page alive) that no page is known to cause. In rounds 1-2 I tried a renderer crash, COOP+COEP isolation and speculation-rules prerender; only Ghost's own `detach()` did it.
- **Killing the browser process from the handler does not help.** The handler itself runs only at the next Playwright call, so it would act no sooner than `ctx.close()` does now. It would add its own risks: Playwright's driver sees a crashed browser in the middle of a call, and a profile that is still locked on Windows makes `_remove_tree` retry.
- **Closing the gap really** needs something that runs while Ghost is idle:
  - A thread that talks to Playwright: not allowed, the sync API is single-threaded.
  - A second debugging connection: more attack surface.
  - The filter proxy, the one part that does run all the time, refusing unapproved hosts while Ghost is idle: it sees only `CONNECT host:443`, cannot tell a document from a script request, and would break ordinary pages.

  None of these is cheap or clearly better.
- **My ruling:** acceptable for this phase, as documented in PROJECT_BRAIN ("A guard that dies is noticed at the next call"). It is an owner's decision in the sense that he should know it exists. I would not spend the last fix round on it.

**2. Can A109's re-read show the model text or an address part it shouldn't see?** No.
- On the refused path the model gets:
  - the checked host;
  - `shown_address` of the new URL (host and at most 100 characters of the path, never the query or fragment);
  - the fixed `unapproved` note.

  It gets no text and no title (`title` is set only after a successful read). `data["url"]` held the approved page's address, but `_elsewhere` overwrites it.
- If the page is still (or again) on an approved site, the original error is re-raised. A read refused because a password would have been in the text therefore stays an error, and nothing partial is returned (`read_text` raises before returning anything).
- What the model sees is exactly what it already sees for any page on an unapproved site (D27), so there is no new exposure. The page-controlled part, up to 100 characters of path, was already an untrusted channel before this change.

**3. Anything else that blocks the owner's acceptance test?** No. Two behaviours to expect, both documented:
- **Step 2:** whether a form that a script submits a moment after the click reaches the site the prompt named is a race (the settle question, which goes to the owner separately). A plain link or submit button is not affected.
- A stop, or a D41 notice, that happens while the click's *result* is being read appears in the next tool result, not in the click's own.

### Strengths of this round
- A108 distinguishes "request gone" from "guard gone" with a round trip instead of error text, so it keeps working if Chromium rewords its messages.
- Ghost's own close is excluded from the `close` handler, so a normal task end never looks like a failure.
- Each new line has a test that fails without it (checked for three of them here).

### Recommendation to the owner
Phase 2b is approved for your acceptance test (`docs/plans/phase-2b-acceptance.md`).
- **Accept knowingly:** a guard session that dies while Ghost is idle is noticed only at the next step. No page is known to cause this.
- **Your decision, separately:** the settle after a click.
- All findings A99-A110 are closed.

---

## Round 4 (the settle after a click, owner-approved; 2026-12-22)

**Verdict: APPROVED** (1 MINOR: A111, a documentation fix).

Reviewed: `git diff HEAD` on top of `cb4d4af`.
- `PlaywrightSession.settle` and `_load_after` (`session.py`);
- the call in `tools._click`, made only when `click_sites - approved` is not empty;
- the fake session, the tests and the docs.

### What I ran

| What | Result |
|---|---|
| `ruff check .` / `ruff format --check .` | All checks passed / 106 files already formatted |
| Default suite, 4 parallel groups | 475 + 1318 (1 skipped) + 17 + 5 = **1815 passed, 1 skipped** (matches) |
| `-m browser`, 531 ids in 6 parallel parts | 89 + 89 + 89 + 88 + 86 (2 skipped) + 86 (2 skipped) = **527 passed, 4 skipped** (matches) |
| Rule removal (scratch copy): no early end when the named site opened | `test_the_wait_ends_as_soon_as_the_named_site_opens` fails (the wait took 0.547 s); the other 10 settle tests pass. I did not repeat the developer's other four removals |
| Probe (lab): after the click a script submits the form to `pay.test/take`, which redirects 302 → `pay.test/next`, which redirects 302 → `evil.test/x` | `settle` took 0.161 s. At its return: `opened=[pay.test/take, pay.test/next]`, `stopped=[evil.test/x]`. After the permission ended: evil got nothing, and the window was still on `shop.test/p` |

Not run: `-m desktop`, real sites, a real console Ctrl+C.

### The orchestrator's questions

1. **Can a page use the wait to reach another site, lengthen the wait, or slip in a third-site hop?** No.
   - The guard's rule is unchanged: during the wait only approved sites and the sites the prompt named are allowed. A third site is stopped whenever its request is decided, and any stop ends the wait early.
   - The wait is bounded by a fixed deadline: 50 ms `wait_for_timeout` slices (a timer in Playwright's driver, which a busy page cannot stall), and a `load` wait capped at the time left (at least 50 ms). At most about 0.55 s in total.
   - A page can only *shorten* the wait, by causing a stop or opening the named site.
   - The permission still ends in the executor's `finally`, which the wait does not touch.
2. **Can a hop arrive after `settle` returns, while the permission is still set?** Yes, but only to a named or approved site.
   - The `load` wait does not guarantee every hop is seen: if the new document has not committed yet, the old page's `load` state can already be satisfied.
   - After `settle`, `_click` still calls Playwright (`take_navigation`, then `_page_data` reads the page). Events decided there still see the permission, until the `finally`.
   - So a later hop to the *named* site can still be allowed until the tool returns. A hop to any *third* site is stopped at any time, as my probe shows.

   This is the same window as before the change (the permission always covered reading the result); the docs describe it wrongly (A111).
3. **Ctrl+C, Stop and a broken guard during the wait.**
   - **Ctrl+C:** it comes out of a slice at once (`test_ctrl_c_during_the_wait_comes_out_at_once`). The `finally` clears the permission, and the row is written as `cancelled`.
   - **Stop:** the cancel token is checked each slice. It raises `Interrupted`, and the call is `cancelled` although the click ran. That is acceptable: resume treats a `cancelled` row as "may have run" (`agent/graph.py:559`), so the click is never repeated.
   - **Broken guard:** `alive` turns false and the loop ends. If the window is closed, `wait_for_timeout` raises, which also ends it. The click's result then fails at `_page_data` with the fixed "closed or stopped" error.
4. **Tests and docs.**
   - Tests: the 11 new browser tests and 6 default tests cover each branch I could name: early end on the named site, a stop, nothing happening, no wait when nothing new is named, Ctrl+C, Stop, and a broken guard.
   - PROJECT_BRAIN records the A108 gap correctly as accepted knowingly by the owner on 2026-12-22. The A108 limitation (line 78) and its log entry say so accurately.
   - Acceptance step 2 is right.
   - D39 and the LEARNING_GUIDE answer each have one inaccurate sentence: A111.

### A111 [MINOR] D39 and the LEARNING_GUIDE describe the end of the click's permission inaccurately
- Where:
  - `docs/DECISIONS.md` D39: "The permission still ends with the click; what happens after the wait is judged by the approved sites only".
  - `docs/LEARNING_GUIDE.md:600`: "So the permission is not lengthened; the click just does not return until the page has had half a second to act".
- Problem:
  - The permission ends when the click *tool* returns, which is after the wait **and** after the result's page read (`_page_data`, which can take a second on a page with many frames). Requests decided during that read still see the named site.
  - And the wait does lengthen the permission by up to 0.5 s in time; the "not lengthened" wording is spin, and the owner will repeat it in interviews. PROJECT_BRAIN's earlier version said so plainly.
- Evidence: `executor.py:445-459` (the permission is cleared in the `finally` after `_run`), and `tools._click` (`settle`, then `take_navigation`, then `_page_data`). My probe shows the second hop being decided after `settle` returned.
- Recommendation: say, in both places, "the permission ends when the click tool returns (after the wait and after the page has been read for the result); the wait makes the click, and so the permission, up to 0.5 s longer; anything later is judged by the approved sites only".
  - Optional, if the owner prefers the tighter rule: `_click` could clear `web.click_urls` right after `settle`. The A109 case at 0 ms is now covered by the wait itself.
- Why it matters: the docs are what the owner uses to explain the security boundary; "the window is open a bit longer, by design" is a better answer than "it isn't".

### Recommendation to the owner
The settle is implemented as approved, bounded, and does not widen where the window can go. Fix the two sentences (A111) whenever convenient; they do not block the acceptance test.
