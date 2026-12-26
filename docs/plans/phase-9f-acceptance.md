# Phase 9f: the owner's test

**Status:** accepted by the owner on 2026-12-26 ("all steps matched"). The audit log shows steps 1 and 2 (rows 124-127) and two scheduled listings that ended by themselves (118-123, 128-131). It shows no scheduled run that had to wait (step 4), no Run now, switching off or Delete (5, 7); a refused schedule (6) leaves no row. Automated tests cover those, and the orchestrator tried a waiting scheduled run with the real model

Needs `ghost ui` with this phase and the made-up folder `C:\Users\Public\ghost-9f` (`notes.txt`, `trips.csv`, `reports\november.txt`). About 25 of the 100 free Groq requests of a day. Steps 2 to 4 need a time a few minutes ahead: pick **Once**, today, two minutes from now.

| # | Do | Expect |
|---|---|---|
| 1 | Start "Read notes.txt in C:\Users\Public\ghost-9f and tell me the rent". When Ghost asks, do **not** answer for two minutes. Then press **New task** | The task stops. The sidebar shows **Waiting for you** with a count; the task is listed there |
| 2 | Press **Resume** there and approve | Ghost asks the same question again, then answers 740 euro. The task leaves the list |
| 3 | **Schedules**: "List the files in C:\Users\Public\ghost-9f with their sizes", once, in two minutes. Switch to another browser tab and come back after four minutes. (If you started `ghost ui` in your own console, close the tab instead and open the printed address again) | It ran without a question. The schedule shows "Last run ...: done"; open it to read the result |
| 4 | Schedule "Read notes.txt in C:\Users\Public\ghost-9f and tell me what to do", once, in two minutes, and stay on another chat | What you have open stays open. The tab title and "Review request" say that Ghost waits. Do not answer: the schedule then says "waits for you". Resume it under **Waiting for you** and approve |
| 5 | Press **Run now** on the schedule of step 3 | It starts at once and ends by itself |
| 6 | Try to schedule "List C:\Windows" | Not saved: the folder is not one of yours |
| 7 | Switch a schedule off and on, then press **Delete** | Off: no next run. Delete asks once more, then it is gone |
| 8 | Optional, takes over an hour: a schedule at a time when Ghost is closed, then start Ghost more than an hour after it | "Missed the run of ...". Nothing starts by itself; Run now works |

Good to know:

- The orchestrator tried step 3 with the page closed, and Ghost killed during a question, with the real model on 2026-12-26 (before the fix round).
- Ghost runs schedules only while `ghost ui` is running. A closed browser tab is fine.
- After a run that read a private file, the schedule keeps Ghost's own record of what it did, not the model's summary.
