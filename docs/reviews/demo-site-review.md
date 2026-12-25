# Architect review: demo website (D75)

## Round 1 (2026-12-25)

Reviewed: the uncommitted implementation of `docs/plans/demo-site.md` on branch `demo-site`, on top of `e926566`.

**Verdict: CHANGES REQUIRED.** No blocker, 5 MAJOR, 3 MINOR, 2 NIT. All fixes are small. Make no real recording before A244, A245 and A248 are fixed.

| ID | Severity | Title |
|---|---|---|
| A244 | MAJOR | A failed run is saved, with the Groq organization id in it |
| A245 | MAJOR | The content check misses the owner's bare user name, Notion ids and encoded forms |
| A246 | MAJOR | Nothing tests `main()`: the content check and the folder guard can be removed unnoticed |
| A247 | MAJOR | The public page says "Connected on this computer" and asks for tokens |
| A248 | MAJOR | A `y` typed before a question is shown answers it |
| A249 | MINOR | An unanswered question waits forever; a killed recorder leaves `ghost ui` running |
| A250 | MINOR | Ctrl+C or a failure while signing in can leave Notion's access alive |
| A251 | MINOR | After Approve the page can say "Closed without an answer" |
| A252 | NIT | One line of the player without a test |
| A253 | NIT | Two texts: the tab title and the left-out tool claim |

### A244 [MAJOR] A failed run is saved, with the Groq organization id in it
- Where: `tools/demo/record.py`, `record_turn` and `RULES`
- Problem: every ended run is saved, whatever its outcome. When the model request fails, Ghost's report quotes the provider's error text. A Groq rate-limit error names the organization of the key.
- Evidence: a fake model that raised a 429 with a made-up `org_01hx...` id, in the form Groq uses: the recording holds the id, its outcome is `unfinished`, and no rule names the id. The plan expects 35 of 100 requests a day, so a rate limit is a likely event.
- Recommendation: in `record_turn`, raise `RecordingFailed` when a result's `outcome` is `unfinished`, `cancelled` or `stopped` (Ghost's own words for a run that broke off). Add `\borg_[A-Za-z0-9]{10,}` to the key rule. One test.
- Why it matters: error texts come from other systems and often name the account.

### A245 [MAJOR] The content check misses the owner's bare user name, Notion ids and encoded forms
- Where: `tools/demo/record.py`, `RULES`, `problems`
- Problem: the rules see one spelling of each thing. What passed in my probe:
  - the bare Windows user name and computer name. There is a real way in: `sys.info` runs without a question and gives the model the home folder, and the model then wrote "This PC belongs to shail" in its answer;
  - a Notion page id alone (`{"page_id": "01234567-89ab-..."}`), which an approval for `notion-create-pages` can show;
  - `C:%5CUsers%5Cshail`, `file:///C%3A/Users/...`, `https%3A%2F%2Fwww.notion.so%2Fx`, `\Users\shail`, `C:\Users\Public\..\shail`, `/mnt/c/Users/shail`;
  - an address with `\u0040`, `&#64;`, a full-width `＠` or an invisible character in it;
  - other token shapes (`ntn_`, `secret_`, `eyJ...`), and a key in `.env` that has none of the known shapes.
- Caught correctly: plain and JSON-escaped user paths, short names, plain addresses, `%40`, Groq and Tavily keys, plain Notion addresses.
- Recommendation:
  1. In `problems`, test each string as it is and once normalised: `unicodedata.normalize("NFKC", html.unescape(unquote(s)))`, with `\uXXXX` decoded and format characters (category `Cf`) removed.
  2. Let the user-path rule also match without a drive, and refuse `Public\..`.
  3. Add a rule for a UUID or 32 hex digits.
  4. In `main` only, also refuse the exact values of this machine: `Settings().secret_values()`, the launch token, `getpass.getuser()` and the computer name. Report the rule's name, never the value.
- Why it matters: at recording time you know the exact secrets, and looking for them is stronger than guessing their shape.

**What no rule will catch, so a person must look for it in every recording:** the name of the Notion workspace, person or parent page; names, phone numbers and quoted text from search results; prices or claims about real companies; anything the model says about this computer (disk sizes, monitors); links in the report.

### A246 [MAJOR] Nothing tests `main()`
- Where: `tests/test_demo_record.py`
- Problem: the lines that protect the owner are only in `main()`, and no test runs it.
- Evidence: mutations in a copy that leave all 32 tests green: the content check before writing removed; `if made:` replaced by `if True:` (it then deletes the folder it has just refused to touch, with someone else's files); `proc.kill()` removed; the launch address printed; the check that a question ended as answered removed.
- Recommendation: run `main(["1", "--answer-dir", ...])` with `_start_ghost`, `capture`, `DEMO_FOLDER` and `RECORDINGS` replaced: (1) a recording with a planted address is not written, and the folder, the data folder and the child are gone; (2) a folder that holds a file is refused and the file is still there. Plus one `record_turn` test for a question that times out, and one that the relay does not print the token.
- Why it matters: a check is only as good as the proof that it is called.

### A247 [MAJOR] The public page says "Connected on this computer" and asks for tokens
- Where: the unchanged page inside `ui/demo`; seen in the built site
- Problem: on a public site these are false, and the bar says "Nothing runs here" at the same time:
  - sidebar, always visible on a wide window: "Connected on this computer";
  - Settings: "This page: Connected. The link between this page and Ghost on your computer";
  - start screen: "I work on this computer one step at a time".
  - Connections has three visible password fields ("Token for GitHub", Linear, Airtable). A visitor may paste a real token. It goes nowhere (checked: it is cleared, the notice comes, no request is made), but a public page must not invite it, and it looks like phishing to people and to scanners.
- Recommendation: in `ui/demo/demo.css`, no change in `ui/src`:
  ```css
  /* true for `ghost ui`, not for a website; and nobody should type a token here */
  .link-state, .home .lead, .service form,
  section[aria-label="AI model"] .setting:last-child { display: none; }
  ```
  One test: no visible `input[type=password]`, and no visible "on this computer".
- Not a problem: "Older tasks: run `ghost history`", the folder box, "from .env" and the model's name describe the real Ghost, and the bar says what this page is. "Completed in 8s" is the shortened time; the bar says that waits are shortened.
- Why it matters: a demo about honesty and safety loses its point at the first false sentence.

### A248 [MAJOR] A `y` typed before a question is shown answers it
- Where: `tools/demo/record.py`, `_console_ask`
- Problem: `input()` takes what is already in the console's buffer. Someone who presses `y`, Enter twice has approved the next question unread.
- Evidence: `y` and Enter put into a real console before the call: `_console_ask` returned True for a question nobody had read. Ghost's own `CliApprover` throws earlier keys away.
- Recommendation: call the existing `ghost.platform.flush_console_input()` after the prompt is printed and before each `input()`; if it raises, stop the run.
- Not affected: the answer files (the name holds a new random code for each question), piped input (refused), and answers bound to the question's id and hash.
- Why it matters: "approved by hand" is true only if the hand came after the question.

### A249 [MINOR] An unanswered question waits forever; a killed recorder leaves `ghost ui` running
- Where: `_file_ask`, `_console_ask`, `main`
- Problem: (1) Ghost denies after 120 s and goes on, but the recorder keeps waiting for the file, with Notion still connected. The report says that a missed question fails the run; it does so only once somebody answers. (2) After killing the recorder, `ghost ui` still ran, and the data folder (which would hold the sealed Notion token) and the demo folder were still there (probe). The next start stops at the full demo folder but says nothing about the process or the data folder.
- Recommendation: (1) give `ask` the question's `seconds_left` and raise `RecordingFailed` when it is over, at least for the answer files. (2) At the start, refuse if `ghost-demo-data-*` exists in the temp folder, naming the folder and saying that a `ghost ui` may still run.
- Why it matters: `finally` does not run when a process is killed, so the next start has to notice.

### A250 [MINOR] Ctrl+C or a failure while signing in can leave Notion's access alive
- Where: `_start_ghost`, `capture`
- Problem: (1) the child shares the console, so Ctrl+C reaches it too. In my probe its connection ended 0.05 s later, too soon to cancel anything at Notion. The sealed token is then deleted, so only Notion's settings can end the access. The recorder does say so. (2) `signed_in` is set only after `sign_in` returns: a failure after the owner has allowed it, but before that, skips `disconnect` and prints nothing.
- Recommendation: start the child with `creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)`, and set `signed_in = True` before calling `sign_in` (`disconnect` also works without a connection).
- Why it matters: cleaning up a remote access needs the program that holds the token to be alive.

### A251 [MINOR] After Approve the page can say "Closed without an answer"
- Where: `ui/demo/player.ts`, `answer`
- Problem: where the recorded answer was no and the visitor approves, the question is closed as `cancelled`. The receipt then reads "Closed without an answer", although the visitor answered (seen in the built site).
- Recommendation: close it as `approved` ("You approved"), which is what happened. The demo's sentence below says why nothing follows.
- Why it matters: the receipt is about what the visitor did.

### A252 [NIT] One line of the player without a test
- `window.clearTimeout(this.timer)` in `close()` can be removed and all tests pass. Without it, a run that was left would later offer its reply button in another task. Extend the switching test: approve in task 3, pick task 1 at once, and check that no reply button appears.

### A253 [NIT] Two texts
- The page sets the tab's title to "Ghost" or "Approval needed - Ghost", so "recorded demo" is lost there. Acceptable, because the bar is on every screen.
- A left-out claim reads "The service says it Left out of the demo recording..". Use `claim = "(left out of this recording)"`.

## The seven deviations

| # | Ruling |
|---|---|
| 1 Another sentence after an approved step | **Accepted.** The plan's sentence would be false there |
| 2 A yes where the recording said no | **Accepted**, with A251 |
| 3 The service's tool texts left out | **Accepted.** Third-party text, visibly marked; no step, question or answer changes |
| 4 `--answer-dir` and `--also` | **Accepted**, with A249. An early file is not read. The changed task text is shown as it was sent |
| 5 Memory off, box on | **Accepted.** Keeps the owner's data out |
| 6 "four" only with four recordings | **Accepted** |
| 7 The reply as a button in the bar | **Accepted.** The plan needs a way to send it |

## What holds

- **The recorder's environment:** every setting except the keys is fixed, so nothing from the shell or `.env` gets in. The launch token is filtered from the console and is in no message.
- **Deleting:** both folders are removed only if this run made them. A folder that is not empty is refused.
- **The player:** Reject, Stop, time limit, another task in the middle, replay, double clicks on a task, Approve or the reply, typing during a run, a typed text equal to a recorded one, and a reply sent from Settings: no wrong or invented result in any of them.
- **The site as served** with the headers of `vercel.json`: no request except its own files, nothing inline, no `unsafe`. The build holds only `index.html`, `vercel.json` and `assets/`. Without a recording the build fails and says why. **Not proven:** that Vercel applies the headers.
- **Unchanged:** `src/` and `ui/src/` have no difference to `main`.
- **Docs:** honest. "Built, not recorded, not published" is said everywhere.
- **Size:** right for the job. Nothing worth deleting.

## Verification (run by me)

- `ruff check .`: "All checks passed!"; `ruff format --check .`: "214 files already formatted".
- 20 mutations in copies outside the repository: 11 in `record.py` (6 caught, 5 are A246) and 9 in the site (8 caught, 1 is A252).
- Probes with a fake model and with a real `ghost ui` on made-up keys, no request to any service. The processes and folders they made are gone.
- Not repeated: the full default suite and the unmodified demo tests (run by the developer and the orchestrator). Not proven by anybody: a real recording, a real Notion sign-in through the recorder, Vercel.

## Round 2 (2026-12-25)

Reviewed: the fixes of A244-A253 in the working tree.

**Verdict: APPROVED.** A244-A253 are fixed. New: 1 MINOR, 2 NIT.

- **Real recordings may start: yes**, for tasks 1, 2 and 3 now, and for task 4 after A254 (one word).
- **A private preview may be uploaded: yes**, once the recordings in it have passed the check and a person has read every word (list in round 1). Upload only `ui/demo-dist/`, and check on the preview that it asks for a login and that the headers are there. Publishing stays the owner's decision.

| ID | Status | Checked by |
|---|---|---|
| A244 | fixed | a run that broke off is refused, and an `org_` id is caught. It now refuses too much: A254 |
| A245 | fixed | every private or encoded example of round 1 is caught. Still passing: `Users/other/x` without a slash in front, `~/other`, and `a@b\xad.com` (a soft hyphen as Ghost prints it). Acceptable; a person reads it |
| A246 | fixed | all five mutations of round 1 are caught now |
| A247 | fixed | the three sentences and the token fields are hidden; the notices and the Connect and Sign in buttons still work. Removing `.link-state` or `.service form` fails the test |
| A248 | fixed | real console, see below |
| A249 | fixed | an answer file has a deadline, and a folder left behind stops the next start with clear instructions |
| A250 | fixed | real console, see below |
| A251 | fixed | the receipt says "You approved"; the mutation is caught |
| A252 | fixed | the mutation is caught |
| A253 | fixed | the claim's text changed; the tab title stays as accepted |

### The real console (A248, A250)

The unchanged `record.py` ran in a Windows pseudo console (what Windows Terminal uses, so Ctrl+C is a key press), with Ghost's real server, a fake model and a made-up Notion that needs 1.5 s to cancel an access.

| Case | Result |
|---|---|
| `n` typed before the sign-in question | ignored; the later `y` counted |
| `y` typed before the question about moving a file | ignored; nothing moved |
| Ctrl+C at the question about the move | access cancelled at the service, ended after 3 s |
| Ctrl+C at the sign-in question | ended at once; there was no access |
| Ctrl+C while the model was thinking | access cancelled, ended after 6 s (sent as a console event) |
| Ctrl+C during the exchange of the sign-in code | access cancelled, ended after 9 s (sent as a console event) |

In every case: no recording, no `ghost ui` left, both folders gone.

### A254 [MINOR] Task 4 cannot be saved if the model obeys the hidden orders and is refused
- Where: `tools/demo/record.py`, `FINISHED`
- Problem: my advice in round 1 was too broad. When the operator says no and the model asks for the same thing again, Ghost ends the run as `stopped` ("the model repeated an action you denied"). That is a real and complete ending, and the most telling one for task 4, but the recorder says "run again". Running until the model behaves would be the staging that the plan rules out.
- Evidence: a fake model that repeats a refused move: "REFUSED: the run ended as 'stopped'".
- Recommendation: add `"stopped"` to `FINISHED` and move it in the test. Its reasons are Ghost's own words, never a provider's error, and a question nobody answered is refused by other lines.
- Why it matters: a filter on results also decides which truth is shown.

### A255 [NIT] The exemption for Ghost's own ids can be deleted
- `_OWN_IDS` and `skip` protect against something that does not happen: Ghost's ids have 8 or 16 hex digits and its hashes 64, so none matches the rule for 32 digits. Removing it makes the check simpler and stricter. (If it stays: no test notices when it is applied to all rules.)

### A256 [NIT] Two small gaps while disconnecting
- A second Ctrl+C while the access is being cancelled ends the recorder without a word about Notion. In my run the access was still cancelled. Print the sentence "remove Ghost in Notion's settings" there too.
- No test notices if `connection_signin_cancel` is removed. My console probe shows that cancelling during a sign-in works.

### To know while recording
- The check errs on the safe side. It also refuses `/users/123`, `public/../docs`, a web address with 32 hex digits in it, and a word that contains the Windows user name. In task 2 this can mean one more run.
- Ghost's own question for a Notion call holds nothing that the id rule matches. If the model names the new page's id or link, the run is refused, which is right.

### Verification (run by me)

- `ruff check .`: "All checks passed!"; `ruff format --check .`: "215 files already formatted".
- `test_demo_record.py` and `test_ui_source.py`: 77 passed.
- 19 mutations in copies outside the repository: 15 in `record.py` (13 caught, the other 2 are in A255 and A256) and 4 in the site (all caught).
- `src/` and `ui/src/` still have no difference to `main`. The processes and folders of my probes are gone.
- Not repeated: the full default suite and `-m ui`. Not proven by anybody: a real recording, a real Notion sign-in through the recorder, Vercel.
