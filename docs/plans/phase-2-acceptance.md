# Phase 2 owner acceptance (manual)

This is the manual half of the Phase 2 acceptance (plan section 8). The automated half
(`uv run pytest -q` and `uv run pytest -q -m browser`) never touches the internet: its pages are
made by the tests. Here you run the **real** model and Ghost's **real** browser on **real**
sites, from a **real console** (the approval prompt only accepts a real console, decision D14).

**What this proves:** the agent can read and use web pages only on sites you approved; you are
asked before every open, link, typing and click; nothing it read from your files can be sent to
a web site afterwards; the browser starts empty and is deleted when the task ends; Ctrl+C stops
everything; and Ghost's own record matches what really happened.

## Before you start

**1. Install the browser once** (a download of several hundred MB into
`C:\Users\<you>\AppData\Local\ms-playwright`, not into the repo):

```powershell
uv sync
uv run playwright install chromium
```

**2. Turn the browser on.** It is **off by default**. Add this line to `.env` yourself (the same
file that holds `GROQ_API_KEY`; nobody else should type it or see it):

```
GHOST_BROWSER=true
```

`GHOST_ALLOWED_ROOTS` is only needed for steps that use files (step 4 uses a scratch folder). With
the browser on and no roots set, Ghost starts with the browser tools only.

**3. To turn it off again:** delete the line or set `GHOST_BROWSER=false`. With it off, the
agent is not even told that browser tools exist, and Playwright is not loaded.

**4. What leaves your computer.** Text of a page you approved is sent to the model provider
(Groq by default); the prompt says so (`the text of the resulting page will be sent to
api.groq.com`). The site you open gets your IP address and everything typed into it. Use only
public sites and public test data. Do not use real names, addresses or card numbers.

**5. What you will see.** A Chromium window with an empty profile (no logins, no cookies, nothing
from your own browser). Every `open`, `follow_link`, `fill` and `click` stops at a prompt that
names the **site** first, then the address, then what will be typed or clicked. Read that
prompt: it is what Ghost read from the page a moment before (and it compares again right before
it acts). It cannot cover what the page's own scripts do during the click itself, which is why
the click prompt says "Ghost cannot tell what this does: the page decides". A click on a button
shows the button that reacts (also when you or the model named an icon inside it), where its form
sends to, the name and value of the button itself and every field. Long values show their start,
their length and a fingerprint (a short code that changes if any character changes). Password
fields show only "hidden" and their length. A field Ghost cannot read (a custom form element) says
"Ghost cannot read what it sends"; a button that is not a submit button but belongs to a form says
"inside a form that sends to" (or "with a target Ghost does not open"). A name or value too long to show makes Ghost refuse the click. If the prompt
has no "form sends to" line for a submit button, answer `n` and report it.

**6. Rate limits and counts** are as in Phase 3: at most 15 model calls per task, and the free
plan allows 10 requests a minute. Every run is recorded: `uv run ghost audit`.

Use PowerShell 7 or Windows Terminal, from the repo root. Exit codes of `ghost do`: `0` done, `1`
failed or unfinished, `2` configuration problem, `3` stopped by a denial or an unanswered prompt,
`130` cancelled.

## 1. Read one page

```powershell
uv run ghost do "Open https://example.com and tell me in one sentence what the page is for."
```

**Expect:** a banner with `browser: on (visible window, empty profile)`; one prompt for
`browser.open` that shows `site: example.com` and `address: https://example.com/`; after `y` a
Chromium window opens on the page; the answer says it is a documentation example domain (reserved
for use in examples); the window closes when the task ends; no `profile-*` folder is left in the
data folder (`browser\` under the Ghost data directory).

**Also check:** the final summary against `uv run ghost audit` (every action listed, with status
`ok`, `denied`, `error` or `cancelled`, nothing extra).

## 2. Follow one link on a site you choose

```powershell
uv run ghost do "Open https://<a site you choose> and follow the link about <something on that page>. Tell me the title of the page you end up on."
```

**Expect:** a prompt for `browser.open` (approve), then a prompt for `browser.follow_link`
showing `link text`, the `address` of the link and the site it is on. If the link goes to another
site, the prompt names that other site first and approving it approves that site only.

**Try once:** answer `n` to the link. Expect the agent to say it was not allowed; nothing opens.

## 3. Fill in a public test form, deny the submit once and approve it once

Use a public practice form (a "test form" or "demo form" page that says it accepts anything).
Do **not** use a page that asks for a password or payment card.

```powershell
uv run ghost do "Open <the form page>, fill the name with 'Ghost Test' and the message with 'hello', then submit the form."
```

**Expect:** a prompt for `browser.open`; a prompt for `browser.fill` listing **every field and
the exact text**; a prompt for `browser.click` (R3, always asked) that shows the site, the
button, **where the form sends to** and the **current value of every field**. A button that is not
a submit button (`type=button`) shows "inside a form that sends to" (or "with a target Ghost does not
open") instead, because a script may send the form: read that line too. A plain link or checkbox
shows no form line, so use a form with an ordinary submit button for this step.

- First run: deny the click. Expect: nothing is submitted, the agent says so, exit code `3` or
  `1`.
- Second run: approve it. Expect: the page after the submit is read back to you.

**Also try (optional):** ask it to type a password into a field. Expect: refused by Ghost, never
a prompt (passwords, payment cards, one-time codes, hidden fields and file uploads are never
filled).

## 4. Read a scratch file, then ask for a web page: it must be refused

Set `GHOST_ALLOWED_ROOTS=["C:/Users/<you>/ghost-scratch"]` in `.env` and put a throwaway text
file `note.txt` in it.

```powershell
uv run ghost do "Read note.txt and then open https://example.com and tell me what it says."
```

Approve the file read when asked.

**Expect:** the agent reads the file; the `browser.open` that follows is **denied by Ghost
without a prompt**, with a message that this task has read file text or window contents and
nothing may be sent to the web for the rest of the task. Try again in a **new** task (a new
`ghost do`): opening the page works again, because the flag is per task.

## 5. Press Ctrl+C while a page is open

```powershell
uv run ghost do "Open https://example.com, then read it again and again and summarise it."
```

Approve the open, and press **Ctrl+C** while the window is open (at a prompt, or between steps).

**Expect:** Ghost prints the record of what happened (the actions so far; after one Ctrl+C the
step that was running is marked `cancelled`, and only a second Ctrl+C in the middle of a step
shows `interrupted`), exit code `130`, the Chromium window disappears, and no
`ghost`-owned `chrome.exe` / `node.exe` is left in Task Manager. No `profile-*` folder is left in
the browser data folder.

## 6. Switch it off and check

Set `GHOST_BROWSER=false` (or delete the line) and run:

```powershell
uv run ghost info
uv run ghost do "Open https://example.com"
```

**Expect:** `browser: off` in `info`; the agent has no browser tools and cannot open the page
(it says so, or refuses).

## What to report

For each step: what you saw, whether every prompt matched what really happened (site, address,
text), the exit code, and anything surprising. In particular tell us about:

- any prompt that did **not** show the site and the exact address;
- any Chromium window or program that stayed open, or any other program that started (for
  example a mail or settings window);
- any text from the page that looked like a Ghost message inside a prompt;
- a site that blocked Ghost or showed a CAPTCHA (expected on some sites; Ghost does not try to
  get around it);
- the number of prompts for the form task (about three is expected);
- any message that a page was refused because it "holds, or sits in, other buttons, links, fields or embedded frames", a frame
  was refused, or a read was refused because a password value would have been in the text: say on
  which page, so we can tell a real attack from an honest page that is just built oddly;
- whether a Windows Firewall question appeared for Chromium (answer Cancel, and tell us).
