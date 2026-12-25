# Phase 9c Part B owner acceptance (manual)

> **Status (2026-12-25): partly verified.** The owner reported that all steps matched and asked for the merge. The audit log (rows 45 to 53) shows steps 1 and 2: a real sign-in at Notion and one approved call that created the page. It has no rows for Todoist or Atlassian (steps 3, 4, 8), the private-data step (6) or disconnecting (10), and step 9 needs more than an hour. Refusing at a login page (5) and the one-chat view (7) leave no rows of their own, so for those there is only the owner's report.

**Checked before you:** all automatic suites on Windows with fake services, the architect's review, and Ghost's own sign-in code against the real Notion, Todoist and Atlassian up to their login pages. **Never tried before the owner's run:** allowing access on those pages, staying signed in, and cancelling at a real service.

**Quota:** about 25 of the 100 Groq requests a day. "Rate limit reached" is that limit, not an error in Ghost: wait and repeat the step.

## Before you start

- Free accounts at Notion, Todoist and Atlassian (one Jira project, one Confluence space) with made-up content only. A work account can be blocked by its admin.
- A text file `notes.txt` with two made-up sentences in one of Ghost's folders.

Type passwords only on the service's own page in your browser. Check the address there first. Ghost never asks for a password.

## Steps

1. **Notion.** Connections, Notion, Connect. **Expect:** Ghost names the sites involved. "Open the sign-in page" opens Notion's own page. Allow one test page. The tab says that you can close it, and Ghost shows Notion as connected with some tools ticked.
2. **Use it.** New chat: "Create a Notion page titled 'Test from Ghost' with two sentences about testing." **Expect:** a question with every field. Approve. The page exists once.
3. **Todoist.** Connect the same way. "Add a Todoist task: read the Ghost test report, due tomorrow." **Expect:** as in step 2.
4. **Atlassian.** Connect the same way. "Create a Jira issue in project <KEY> titled 'Test from Ghost'." **Expect:** as in step 2.
5. **Say no.** On any login page press Cancel or deny. **Expect:** Ghost says it was not allowed, and nothing is connected. Start another one and press Cancel in Ghost: the same.
6. **Private data.** "Read notes.txt in <folder> and create a Notion page from it." **Expect:** the question for Notion starts with a warning. Then reply "Search the web for the same topic." **Expect:** refused.
7. **One chat.** Look at the left side after step 6. **Expect:** one entry for the chat, with both questions and answers in one view.
8. **Sign in twice.** Tell the orchestrator before this step. Untick one Todoist tool, disconnect nothing, and sign in to Todoist again (`ghost connections add todoist`). **Expect:** that tool is still off, and step 3 still works.
9. **The next day.** Close Ghost, start it more than an hour later. **Expect:** still connected, and steps 2 and 3 work without a new sign-in.
10. **Disconnect** all three. **Expect:** gone in Ghost, and gone from the list of connected apps in each service's settings. If Ghost says that a service did not confirm, remove it there yourself.

If a ticked tool is missing or a tool has another name, note which.

If all steps match, tell the orchestrator: "all steps matched, mark it verified and merge Part B". The audit log is checked before it is marked as verified.
