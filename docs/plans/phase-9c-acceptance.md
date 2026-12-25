# Phase 9c Part A owner acceptance (manual)

> **Status: ready.** Nothing here is verified by the owner yet.

**Checked before you:** all automatic suites on Windows, four rounds of the architect's review (approved), Microsoft Learn and DeepWiki through Ghost's own client. With the real model: one whole task with Microsoft Learn, up to an answer that names it. Your first try of step 1 used web search instead (A224, fixed), so repeat it. **Never tried:** GitHub, Linear and Airtable.

**Quota:** about 30 of the 100 Groq requests a day. If a task ends with "Rate limit reached", wait and repeat that step; it is not an error in Ghost.

## Before you start

1. A GitHub repository made for testing, and a fine-grained token that can reach **only** that repository: Issues read and write, Contents read-only.
2. A Linear API key, if possible for a test workspace. Airtable (one test base) is optional.
3. A text file `notes.txt` with two made-up sentences in one of Ghost's folders.

Enter tokens only on Ghost's Connections page. Never put one in a request, a file or a chat.

## Steps

1. **A service without an account.** Connections, Microsoft Learn, connect. **Expect:** "Connected" and three ticked tools. New chat: "What does Microsoft Learn say about AppContainer isolation?"
   **Expect:** a question with the service, its address and the exact search words. Approve. The answer names its source.
2. **GitHub.** Connect it with the token. **Expect:** a list of tools with some ticked, and none that delete. If a line says that Ghost cannot use some tools, note the number. New chat: "Open an issue in <owner>/<repository> titled 'Test from Ghost' with a short text about testing."
   **Expect:** the question shows every field, a long text line by line. Approve. The issue is there, once.
3. **Say no.** New chat, the same with another title, and reject. **Expect:** no issue. Ghost says it was not done.
4. **Private data.** Connect Linear. New chat: "Read notes.txt in <folder> and create a Linear issue from it." Approve the reading.
   **Expect:** the question for Linear starts with "WARNING: This task has read private data". Approve. Then reply: "Search the web for the same topic." **Expect:** refused.
5. **Untick.** On the Connections page untick GitHub's tool for writing issues and repeat step 2 with a new title. **Expect:** no question for that tool, and no issue.
6. **Restart.** Close Ghost and start it again. **Expect:** still connected; step 1 works without connecting again.
7. **Disconnect** GitHub and Linear. **Expect:** gone from the list and from the next task. Delete the tokens at the services too.

If a default tool is missing or a token instruction on the page is wrong, note which: they were written from documentation and could not be checked without an account.

If all steps match, tell the orchestrator: "all steps matched, mark it verified and merge Part A". The audit log is checked before it is marked as verified.
