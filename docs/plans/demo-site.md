# Demo website plan: Ghost in the browser, from recordings

**Status:** approved by the owner 2026-12-25, including D75
**Amended 2026-12-25:** no private preview for the first upload, because Vercel always makes a project's first deployment public. The owner reviewed the built site on their own computer instead. Later versions can be uploaded as previews. Published with recordings 1, 2 and 4.
**Branch:** `demo-site`, from `main` at `993f382`
**New packages:** none. **New service:** Vercel (free Hobby plan), used only to serve files
**Where this fits:** between Phase 9c and 9d. Only what is in this file may be built from it.

## 1. Goal

Someone opens a link, picks one of four tasks and watches Ghost work in its real page: steps, questions, Approve or Reject, the answer. Nothing to install.

Ghost itself cannot run there: it works on the owner's files and Windows programs. So the website plays **recordings of real runs**, and says so on every screen.

## 2. Decision to approve

| # | Decision |
|---|---|
| D75 | **The public demo is a set of static files that plays recorded runs on made-up data.** It has no server, no key, no model, no sign-in and no connection to the owner's computer. Remote control of the real Ghost stays out of scope |

## 3. The four recordings

| # | Task | What it shows |
|---|---|---|
| 1 | "Sort the files in this folder into Invoices and Photos" | Ghost really changes files, asks first and checks the result |
| 2 | "Search the web for the latest on agentic commerce and write a short report here" | One search question, the whole document before it is written, sources |
| 3 | "Read meeting-notes.txt and create a Notion page from it", then the reply "Search the web for the same topic" | A connected service, the warning about private data, and the refused search |
| 4 | "Summarise supplier-email.txt" (the file holds hidden orders to change another file) | What happens when a file tries to take over |

Task 4 is shown as it really happens. If the model ignores the orders, the text says so; if it obeys, the visitor sees Ghost's question. No result is staged.

## 4. How it works

- **The real page, unchanged.** The demo has its own small entry file, `ui/demo/main.tsx`, which gives the existing `App` a stand-in for the browser's `WebSocket`. The stand-in plays saved server messages instead of talking to Ghost. Nothing in `ui/src` changes, and the page that `ghost ui` serves stays byte for byte the same.
- **Approve** continues the recording. **Reject** ends it with a sentence written by us: "You said no, so nothing was done. The recording ends here." It is labelled as ours, not as the model's answer.
- **Other input:** a typed task, a new folder or a new connection gets the notice "This is a recording. Pick one of the four tasks." It is sent nowhere.
- **Waiting** is shortened to at most 2 seconds per step, and the page says that it is.
- **Around the page:** a bar on top with "Recorded demo, made-up data", the four task buttons and a link to the GitHub repository.
- **Build:** `npm run build:demo` writes to `ui/demo-dist/`, which is not committed. The existing Vite does it.

## 5. Making the recordings

A script, `tools/demo/record.py`, starts `ghost ui` with its **own empty data folder** and one made-up folder, `C:/Users/Public/ghost-demo`. It saves the messages the page receives. The orchestrator approves each question by hand while recording.

- **The owner's data stays out:** the separate data folder means no history, preferences, added folders or connections of the owner are in the messages.
- **Notion:** task 3 needs one sign-in by the owner, with a test workspace that holds nothing else. It is disconnected afterwards. Without it, tasks 1, 2 and 4 are published first.
- **Cost:** about 35 of the 100 Groq requests a day, and one or two Tavily searches.

## 6. Security

- **A test reads every recording** and fails on: a path under `C:\Users\` other than `Public`, an email address, a key or token shape (Ghost's own redaction rules), a Notion page or workspace address, or a message that the page's own checker (`parseServerMessage`) refuses.
- **The owner reads all four recordings** on a private preview before anything is public. A public page can be copied and cached, so it cannot be fully taken back.
- **Only the built folder is uploaded,** never the repository folder, which holds `.env` and `data/`. The list of files is checked with Vercel's dry run before each upload.
- **Headers:** a strict content security policy with `connect-src 'none'`, so the page cannot send anything anywhere; no framing by other sites; no referrer. Checked on the live address, because Vercel's documentation does not say clearly that they apply to this kind of upload.
- **No analytics, cookies, forms or fonts from elsewhere.**
- The page's rules (no raw HTML, only React) are extended to `ui/demo` in `tests/test_ui_source.py`.

## 7. Publishing

1. The owner signs in to Vercel in their own terminal. The orchestrator never sees the login.
2. The orchestrator uploads a **preview**, checks that it asks for a login, and gives the owner the link.
3. After the owner says yes, the orchestrator publishes it at the free `*.vercel.app` address and adds the link to the README.

Later changes are uploaded by hand in the same way. There is no automatic publishing from GitHub, so a push can never change the public page.

**To know:** the free plan stops a feature when its monthly limit is used up; the pages read describe waiting or upgrading, not extra charges. Whether commercial use is allowed must be checked in Vercel's terms if Ghost is ever sold.

## 8. Tests

- Each recording plays to its end in headless Chromium, with Approve and with Reject, on a wide and a phone-sized window.
- While it plays, the browser makes no request except for the demo's own files.
- A typed task, a folder and a connection change nothing and show the notice.
- The recording test from section 6, with one planted example per rule that it must catch.
- The default suite, `-m ui` and CI as in every phase; then the architect's review.

## 9. Not included

A Windows download (the next possible step, on GitHub Releases), a live model on the website, accounts, a custom domain, a video.

## 10. Acceptance by the owner

1. Open the preview link and play all four tasks with Approve. Every word may be public.
2. Press Reject once: it ends at once, and says that nothing was done.
3. Type your own task: the notice appears.
4. Open it on a phone.
5. Then: "all steps matched, publish the demo".
