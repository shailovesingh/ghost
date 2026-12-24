# Phase 9b review: search the web, and follow-up chat

## Round 1 (2026-12-24)

**Verdict: CHANGES REQUIRED** (0 BLOCKER, 3 MAJOR, 4 MINOR, 1 NIT)

Reviewed: the uncommitted work on `phase-9b` against `2322930`, the plan `docs/plans/phase-9b.md`, and the orchestrator's fixes A188-A190.

I found no way to send words out without a yes, after private data was read, or more than five times, and no way for a reply to start or resume without the private mark it should have. The one way the search words and the key can leave wrongly is A191: unencrypted, in a very short moment after Stop.

### Verification

- `ruff check .` clean; `ruff format --check .`: 188 files already formatted.
- `test_web_search` and `test_follow_up`: **1 failed, 102 passed** (the failure is A192: it depends on the length of the temporary folder's path). `redteam/test_box` and `test_matrix_box`: 115 passed. `redteam/test_matrix -k "invariant or search or earlier or mark"`: 125 passed. `test_policy`, `test_agent_messages`, `test_browser_proxy`, `test_agent_loop`, `test_agent_resume`: 301 passed.
- 25 mutations in copies outside the repository: 16 caught, 9 not (A193).
- Own scripts for each finding below. No real search, no API call. The full suites, `-m ui`, `-m browser` and `-m sandbox` are the orchestrator's and were not repeated.

### Findings

### A191 [MAJOR] Stop can send the Tavily key and the search words unencrypted
- Where: `src/ghost/tools/web.py` `_tavily`, `abort()`: `s.shutdown(socket.SHUT_RDWR)`.
- Problem: `s` is an `ssl.SSLSocket`. Its `shutdown` first sets `_sslobj = None` and then shuts the TCP connection. Between the two, `send` in the worker thread finds no TLS object and falls back to the plain socket. `abort` runs when Stop or the time limit comes, which can be just when the worker sends.
- Evidence: the real `_tavily` over TLS on 127.0.0.1, with a relay recording the bytes. With the thread switch interval at 1 microsecond: in **37 of 7,184** stopped searches the relay saw `POST /search ... Authorization: Bearer <key>` in plain text. With a 50 ms pause between the two steps: 2 of 3. With Python's default interval: 0 of 182, so it is rare. The existing Stop tests use plain HTTP and cannot see it.
- Recommendation: `socket.socket.shutdown(s, socket.SHUT_RDWR)`, which closes the TCP connection and leaves the TLS object in place. With that one line: 0 of 4,552 and 0 of 3 in the same scripts. Add a test that `_sslobj` is still set when the connection is shut down.
- Why it matters: a safety control must not have a failure mode worse than not pressing it; a rare race with a secret is still a leak.

### A192 [MAJOR] A reply may not learn which file the last task wrote
- Where: `src/ghost/api/session.py` `turn_text`; `src/ghost/agent/record.py` `shown_args`; `ending._for_history`.
- Problem: two causes. (1) The arguments are cut at 160 characters before the path is looked for. JSON doubles every backslash, so a path of about 145 characters or more is cut, no longer matches, and is dropped whole. (2) Only the first 8 actions are kept, and the write is usually the last one.
- Evidence: a 154-character path in a OneDrive folder: the record says `ran: fs.write_text (the text is not kept in the history) -> ok`, without the name. Five searches, three folder calls and then the write: the write is missing, although the record has only 546 of 2,400 characters. `test_ghosts_action_lines_are_in_the_record_without_the_written_text` failed here for reason (1), because my temporary folder has a long path. If the model's own answer names the file, that hides the problem.
- Recommendation: keep the path of `fs.write_text` and `fs.overwrite_text` whole in `shown_args` (this also repairs the history), and take the last actions, not the first. Test both. That also makes the failing test independent of the machine.
- Why it matters: "make it shorter" is the purpose of D68 and step 2 of the acceptance.

### A193 [MAJOR] The private mark of a boxed task, and other promises, are held by no test
- Where: `tests/test_follow_up.py`, `tests/redteam/`.
- Evidence: each of these was changed in a copy, and `test_web_search`, `test_follow_up`, `test_folders`, `test_llm` and the matching red-team tests still passed:
  1. `BoxHost`'s mark read after `end_task` has cleared it (`host._run`). A first task that reads a file would then hand a **clear** mark to the reply. This is the default path on Windows; only the in-process path is tested, and the boxed tests start with an inherited mark.
  2. "No summary of a reply in the history": the rule removed for a boxed task, for a boxed resume and for a resume in this process, and `follow_up` not stored by the boxed registration (4 mutations). Only a new task in this process is tested.
  3. `secret_values()` replaced by an empty list in `LLM._clean` and in `UiSession._folders`.
- The code is right in the cases I ran: a boxed read gives `private=True`, also when the box dies after the read, and a boxed reply keeps no summary.
- Recommendation: one test each for 1 and for the summary rule in the three untested paths; one for each redaction in 3. The other two survivors need none: `self.inherited or` in `LocalHost.end_task` and `self._private or` in `UiSession` repeat what the executor's own mark already holds.
- Why it matters: the mark is the only thing between a file's text and an unasked search.

### A194 [MINOR] Two Ghosts started together after the update: "damaged, delete it"
- Where: `src/ghost/agent/store.py` `TaskStore.__init__`; `__main__._task_store`.
- Problem: the columns are read and then added without a lock. The second process gets `OperationalError: duplicate column name: private`, and `_task_store` reports any database error as "index.db is damaged. Delete it (the list of saved tasks is lost)".
- Evidence: two starts at the same moment on an old `index.db`: one of them failed in 60 of 60 tries. A second start works.
- Recommendation: `BEGIN IMMEDIATE` before `PRAGMA table_info`.
- Why it matters: a harmless race must not end in advice to delete data.

### A195 [MINOR] With every feature on, two long search results end the task
- Where: `src/ghost/agent/messages.py` `History.fit`.
- Evidence: files, memory, browser, vision and desktop on (fixed part 3,852 tokens), a follow-up, results and queries of the largest size: after one search 4,499 of 5,000; after the second 5,105, so `fit` returns False and the task ends with "the conversation no longer fits one request". With results of ordinary length it fits, but with 4,992 of 5,000 after three searches, before any preference. With files only or with the browser there is room (at most 4,802). The task and the newest result are never lost, no request over the budget is sent, and the earlier record goes first, as planned. Two long file reads without web search reach 4,937, so the margin was already small.
- Recommendation: as a last step in `fit`, cut the newest results once more to about 1,000 characters (`observation_content` can do it already).
- Why it matters: ending a task is the worst way to save 100 tokens.

### A196 [MINOR] A search stopped while connecting leaves its connection open
- Where: `src/ghost/tools/web.py` `_tavily.work`, the `if aborted:` branch. This is the orchestrator's observation (a).
- Evidence: `abort` closes `conn` before it has a socket; the worker then connects and raises without closing. With garbage collection switched off, the server still had the connection after 3 s; it closed at `gc.collect()`. Nothing is sent on it.
- Recommendation: `conn.close()` before the `raise` in that branch. With it, the server saw the close at once.
- Why it matters: whoever opens a resource late must also close it.

### A197 [MINOR] README and one line of REDTEAM.md are out of date
- Where: `README.md`; `docs/REDTEAM.md` line 11.
- Evidence: README does not mention web search, that search words go to Tavily or DuckDuckGo, or replies. REDTEAM still says "11 channels plus saved tasks, x 26 attacks"; the code has 13 and 29.
- Recommendation: two or three sentences in README, including what leaves the computer; correct the numbers.
- Why it matters: README is the first thing read, and this is the first feature on by default that sends words to a service other than the model provider.

### A198 [NIT] Two checks in the tool cannot fail
- Where: `src/ghost/tools/web.py` `_run`: `web.searcher is None` and the comparison of `ctx.decided["service"]`.
- Evidence: the policy has already refused the first case, and the service is set once when the executor is built, so the two values are always the same.
- Recommendation: delete them, or keep the first as one `assert`. Otherwise I found nothing to delete.

### The questions

- **Sending without a yes, after a read, or a sixth time.** No way found. The approval and the count are set in `commit()`, after the second decision and the audit row and before the send. A held call is decided again. A killed process leaves a `started` row, which counts and is never repeated. A resume asks again and keeps the count. A box can hold one call at a time, and `begin` is accepted once. The CLI is asked every time. An error or Stop before sending still uses up one of the five, which is the strict side.
- **The inherited mark.** A launch that fails or raises adds no turn and leaves the mark as it was. Turns that drop out of the five do not clear it. A console resume takes it from `index.db`, together with what the task's own rows show. The box's word can only add to it.
- **What sets the mark.** Every R1 tool except pages and searches. Without a mark, as before 9b: file names, window titles and saved preferences. No tool error or denied call I read carries file or window text. An earlier task's text can only come back through `memory.search`, which sets the mark.
- **`ddgs` and the proxy.** Refused by the host list: other hosts, look-alike endings, IPv6 literals and other ports. For the browser the list is `None`, so its rules are the same; the new `stop()` check only makes it stricter. Importing `ddgs` and building its engine opened no connection, wrote no file, started no process or thread and did not change the environment.
- **The host's line for unasked searches (A189).** It is printed by the host from the validated words, so the box cannot suppress or change it. If printing fails, nothing is sent and the audit row ends as `error`.
- **The question's text.** True in every case I could construct. After a resume Ghost asks again, which is stricter than the text says.
- **Secrets.** No place left that knows only the Groq key, apart from the model client, which uses it to log in.
- **The new invariants.** Independent of `reads_private_data` and of the `decision` column, and their break-tests do break them. Limit: invariant 12 compares how many queries left, not their words; a unit test covers the words (that mutation was caught).

### Observation (b): the rename in `sandbox.py`

Not a finding for 9b. `prepare` turns the error into "the box could not be made ready: [WinError 5] ...", printed before a task starts, and the next start builds the copy again. So there is a reason on the console and no task is lost. Every update of `uv.lock` or the source triggers that build, though, so a short retry (about five tries in one second, `PermissionError` only) is worth a small change of its own.

### Later (not findings)

- After a launch that fails, the page offers only a new chat, although the server still has the earlier turns.
- In a chat with the private mark, the search and browser tools are still offered and always refused. Leaving them out would save tokens.

### Not checked

Real Tavily and DuckDuckGo, the real model, Linux, the page in a browser, and `primp`'s source (only its behaviour through the proxy, by the existing tests).

## Round 2 (2026-12-24)

**Verdict: APPROVED.** A191-A198 are fixed. Two new MINOR findings and one NIT; none of them blocks. I recommend fixing A199 and A200 before the commit: both came in with this fix round and both are small.

### Verification

- `ruff check .` clean; `ruff format --check .`: 189 files already formatted.
- `test_web_search`, `test_follow_up`, `test_cli_sandbox`, `test_task_store`, `test_agent_messages`: 180 passed, in the same long temporary folder in which one test failed in round 1.
- 12 mutations in copies: 11 caught. They include six of the seven A193 mutations that needed a test; I did not repeat the one in `UiSession._folders`, which now has its own test. The survivor (the rename retried for every `OSError`, not only `PermissionError`) does no harm.
- Not run, because the orchestrator was running them: the matrix through the box, `-m browser`, `-m ui`, `-m sandbox`. I did not run the full default suite either.

### Status of the findings

| ID | Status | Checked by |
|---|---|---|
| A191 | fixed | the recording relay again, at a 1 microsecond switch interval; see below |
| A192 | fixed | long path, late write and text placed first are named in the record; one gap (A201) |
| A193 | fixed | the mutations above |
| A194 | fixed | interrupted between the two columns, neither is kept, and the next start adds both; the locked case is A200 |
| A195 | fixed | 5,238 random calls of `fit`: True exactly when the estimate is within 5,000; system prompt, task, order of the answers and valid JSON arguments always intact |
| A196 | fixed | mutation caught |
| A197 | fixed | read |
| A198 | fixed | read |
| Rename retry | good | only `PermissionError`, 3 s at most, then the old error |

**A191 in detail.** Stop: 3,386 searches, all past the TLS handshake, 0 in plain text. Time limit: 2,411 searches, 2,217 past the handshake, 0 in plain text. `conn.close()` also drops the TLS object, but at that point nothing can be sent: `abort` has already shut the TCP connection, and I forced a send between the two steps of the close, which failed with `ConnectionAbortedError`. The `close()` in `finally` runs after `abort` or after the worker has ended. I found no other close or shutdown on that path.

**Its test is sound.** It forces the bad order instead of hoping for it, and it fails with the old line. The anonymous handshake also works on Ubuntu 24.04 with Python 3.12.3 and OpenSSL 3.0.13 (tried in WSL, the handshake alone), so no skip is needed. CI has not run it yet.

### New findings

### A199 [MINOR] File text given as the *path* of a write is now kept in the history, up to about 2,000 characters
- Where: `src/ghost/agent/record.py` `shown_args` (`_SHOWN_PATH = 2000`); `src/ghost/agent/ending.py` `_for_history`.
- Problem: the path is kept whole whatever became of the call. A misled model can read a file and then call `fs.write_text` with that text as the path. The call is refused, but `memory.db` keeps the words, although the history promises not to keep written text (A168). Before this round the cut at 160 characters limited it.
- Evidence: a task that reads a file and then "writes" to a path of 110 made-up words: all 110 are in the history entry, for a denied, an invalid and a failed call. The same words as the path of `fs.list_dir`: 10. The reply's record has them too, but a reply carries the private mark. Nothing leaves the computer through this.
- The parser itself holds: text that quotes `"path": "..."`, escapes, an array, a path that is not a string, an unclosed string and text placed first gave no file text. With the key `path` given twice in arguments that the audit log cut, the first value counts, which is the same finding.
- Recommendation: keep the whole path only for a call that ended `ok`, and cut it to 160 characters otherwise, in `_for_history`. Add one test with a denied write.
- Why it matters: every field the model fills in can carry text, also one that is called "path".

### A200 [MINOR] A busy `index.db` is reported as damaged, with the advice to delete it
- Where: `src/ghost/agent/store.py` `TaskStore.__init__`; `src/ghost/__main__.py` `_task_store`.
- Problem: every start now takes the write lock, also when the columns are already there. If another program holds the file for more than 5 s, the start fails, and `_task_store` calls every database error damage.
- Evidence: with another connection holding the lock, a start on an up-to-date file gave "is damaged. Delete it (the list of saved tasks is lost)" after 5.6 s. The statement that was there before (`CREATE TABLE IF NOT EXISTS`) succeeds under the same lock.
- Recommendation: read the columns first, and take the lock and read them again only if one is missing. Report a locked file as "in use, try again".
- Why it matters: this is the second half of A194; the message is the harmful part, not the race.

### A201 [NIT] One case in which a boxed task's file is still not named
- Where: `shown_args`, with arguments from the audit log.
- Evidence: the model puts `text` before `path` and the arguments are longer than 4,096 characters: the audit log cuts the path away, and the record says only that the text is not kept. The tool's schema puts `path` first, so this should be rare.
- Recommendation: accept it and add it to the known limits.

### Not checked

Real Tavily and DuckDuckGo, the real model, and CI.
