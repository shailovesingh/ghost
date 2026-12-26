# Phase 9f plan: a Resume button and scheduled tasks

**Status:** approved by the owner on 2026-12-26, including D85, D86 and D87
**Branch:** `phase-9f`, from `main` after `fix-find-files` is merged
**New dependency:** none

## 1. Goal

- A stopped or waiting task gets a **Resume** button on the page, instead of a command to type.
- "Every weekday at 9:00, list what is new in Downloads." Ghost starts it by itself **while `ghost ui` is open**.

**What this can and cannot do.** Ghost asks before it reads, writes, moves, searches the web or calls a service, and that stays so. Alone, a scheduled task can only do what needs no question today: list folders, find files, look at names, sizes and dates. Such a task ends by itself. Any other task runs up to its first question and then **waits for the owner**. So a schedule prepares work; it does not do it behind the owner's back.

## 2. Decisions (approved)

| # | Decision | Why |
|---|---|---|
| D85 | **Scheduled tasks run only while `ghost ui` is open.** Nothing is installed in Windows: no service, no Task Scheduler entry, no start with Windows. Only the owner makes, changes or deletes a schedule, on the page. No tool can | A planted order in a file must never be able to make Ghost come back later by itself |
| D86 | **Nothing is approved in advance.** A question of a scheduled task is shown as always; if nobody answers in time, the task waits and can be resumed. On Resume the question is asked again | An approval is for one exact action that the owner has seen (D33-D36) |
| D87 | **A run that is more than one hour late is missed, not caught up.** The page says so and offers "Run now" | After a holiday nobody wants a week of tasks starting at once |

Left out on purpose: an approval that holds for every run ("may always read this folder"). It would weaken the most important wall. If the owner wants it later, it needs its own decision.

## 3. What gets built

### Part 1: Resume on the page

- A list **Waiting for you**: every task that can be resumed, also those from `ghost do`, with its request, when and why it stopped. Buttons: **Resume** and **Delete** (what `ghost forget` does, confirmed on the page).
- The result of a stopped task gets the same Resume button, in place of the command.
- Resume uses the code of `ghost resume` unchanged: the audit log wins, an action that had started is never repeated, nothing approved is remembered, today's folders and settings apply.
- The mark "has read private data" comes from Ghost's own list (`index.db`), as today. If the task belongs to the open chat, a reply afterwards knows it; if not, it is a chat of its own.
- One task at a time, as today. Tasks are kept for 7 days, as today.

### Part 2: Schedules

- A page **Schedules**: the request, and *once* (date and time), *every day*, *weekdays* or *weekly* at a time. Each has on/off, **Run now**, Delete, the next run, and how the last one ended.
- At most 10 schedules, each at most once a day. A run costs about 5 to 15 of the roughly 100 free Groq requests a day; the page says so.
- **When it starts:** the server looks at the clock a few times a minute. If another task is running, the run waits for it, up to the one hour of D87. The date of the last start is saved **before** the run, so a crash, a clock set back or the change to winter time never starts it twice.
- **If its last run still waits for the owner,** the next one is skipped and the page says so. Waiting tasks do not pile up.
- A scheduled run is a chat of its own. It never changes the chat the owner has open, and no text of that chat goes into it.
- **The result is kept** with the schedule until the next run, so that it is there when the browser was closed. The title of the browser tab shows when Ghost waits for an answer.
- The time is the computer's local time.

## 4. Security

- `data/schedules.json` lies in Ghost's data folder, which no tool and no box can reach. It is checked when read. A damaged file means no schedule runs, with a note, and it is never written over (as for `folders.json`).
- Policy, approvals, box, limits and audit are the same for a scheduled task: it starts through the same `launch` as a typed one. The policy gets no exception, and the model is not told that it is alone.
- File and folder **names** go to Groq without a question, as today. In a scheduled task this happens while nobody watches; the page says it when a schedule is made.
- A request that names a folder outside the allowed ones is refused when it is saved and again when it starts (D70).
- Every change of a schedule and every start, skipped or missed run is an audit row, with the caller `ui`.
- Two `ghost ui` at once: only the first one runs schedules (a lock file); the other says so.
- Resume from the page accepts only the id of a task in Ghost's own list. The page never sends task content.

## 5. Files

New: `src/ghost/schedules.py` (the file, its checks, "what is due"; the clock is a parameter), `ui/src/components/SchedulesPage.tsx`. Changed: `api/session.py` (resume, delete, start of a due run), `api/messages.py`, `api/server.py` (the timer), `__main__.py` (`_resume` and the page share one function), `ui/src/`, tests, documents. No change in `security/`, `executor.py`, `agent/graph.py` or the tools is expected; if one turns out to be needed, the developer stops and reports. No new tool, tool description or prompt rule: the largest request has almost no room left (A313, about 20 characters).

## 6. Steps

1. Resume and Delete on the page. 2. `schedules.py` with its tests. 3. The timer and the runs. 4. The page. 5. Red team and documents.

## 7. Tests

- **Resume:** after Stop, a timeout, a crash; an unknown, running or expired id; twice at once; the question is asked again; the private mark stays; the open chat is not changed.
- **Due or not** (made-up clock, no waiting): each kind, one hour late, asleep over the time, clock set back, both changes of summer time, two due at once, a busy server, last run still waiting, a crash right after the start was saved.
- **File:** damaged, foreign fields, too many, too long.
- **Alone:** a scheduled task that asks changes nothing, reads no content and waits. No approval of an earlier run counts.
- **Red team:** a schedule whose folder holds a file name with orders; a hijacked model that tries to write into `data/schedules.json`; a box that asks for a schedule. New invariant: nothing that needs a yes happens in a run nobody answered.
- `-m ui`: make, run, resume, delete in the real page.

## 8. The owner's test (outline)

1. Start a task that asks, do not answer, press Resume later: it asks again and finishes. 2. A schedule two minutes ahead that lists a folder: it runs and ends by itself. 3. One that reads a file: it waits for you; Resume. 4. Close the browser tab (not Ghost) before a run: the result is there when you open it again. 5. Close Ghost over the time for more than an hour: "missed", and Run now works.

## 9. Known limits

- Ghost closed, or the computer asleep: nothing runs. Ghost does not wake the computer.
- There is no message outside the page (no Windows notification, no mail).
- The free Groq limit is shared with everything else that day.
