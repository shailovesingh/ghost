# Phase 9b owner acceptance (manual)

> **Status: partly verified (2026-12-24).** The owner reported that all steps matched. The audit log shows the folder step and steps 1 and 2 (rows 10 to 17). It has no rows for steps 3 to 5, so they are still to be confirmed.

**Checked before you:** all automatic suites on Windows, the architect's review (approved in round 2), two real Tavily searches, and one real task with a reply (made-up files). These steps need your Tavily key in `.env`.

**Quota:** about 30 of the 100 Groq requests a day.

## Before you start

1. Stop every running `ghost ui` (Ctrl+C in its window). On branch `phase-9b`, run `uv sync`.
2. Make an empty folder, for example `C:\Users\Public\ghost-9b`, and start `uv run ghost ui`.
3. In Settings, add that folder. **Expect:** Settings also shows "Web search: Tavily". Without this step Ghost does not start step 1 and says which folder is missing (A203).

## Steps

1. **Search and write.** "Create a document about the latest on agentic commerce in C:\Users\Public\ghost-9b."
   **Expect:** Ghost asks to search and shows the words and "Tavily". Approve. Later searches are not asked, but their words appear in the steps. The next question shows the whole document with its sources. Approve. The file is there.
2. **Reply.** In the same view: "Make it shorter."
   **Expect:** Ghost knows which file is meant. It asks to read it, then shows the change (R3). Approve.
3. **Say no.** Click "New chat" and give the request from step 1 again with another file name, but reject the search.
   **Expect:** nothing is searched. Ghost goes on and says the text may be out of date, or it stops and says why.
4. **Private data stays here.** In a new chat: "Read the document in C:\Users\Public\ghost-9b, then search the web for its topic." Approve the reading.
   **Expect:** the search is refused because a file was read. If Ghost searches first and reads afterwards, that is allowed: ask again and say "read it first".
5. **Also in a reply.** Reply to step 4: "Search the web for agentic commerce."
   **Expect:** the page says this chat has read files, and the search is refused. After "New chat" the same request is asked.
6. **Clean up.** Remove the folder in Settings, then delete it.

If all steps match, tell the orchestrator: "all steps matched, mark it verified and merge phase-9b". The audit log is checked before it is marked as verified.
