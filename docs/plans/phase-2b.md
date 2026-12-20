# Phase 2b plan: a click goes where you approved

**Status:** approved by the owner 2026-12-19, including D38–D41. Started 2026-12-20, after Phase 4 was merged
**Branch:** `phase-2b`
**Baseline:** `main` after Phase 4 (`a0b1aec`)
**New dependencies:** none

## 1. Goal

Today Ghost reads a page, predicts what a click will do, and shows you that prediction. Seven review rounds in a row found a page that makes the prediction wrong (A64, A68, A71, A73, A74, A78, A81). This phase stops relying on the prediction alone:

1. **Page scripts can no longer interfere with Ghost's checks** (closes A81).
2. **Ghost checks where the browser really goes** and stops it before the request leaves, if you didn't approve that site.

**Acceptance:**

- In every known trick (A71, A73, A74, A78, A81) and with Ghost's own check switched off in the test, the hostile site receives **no page request**.
- The same holds for redirects, scripts, timers and new windows.
- Ordinary links, forms and same-site redirects work as before.
- When Ghost blocks something, the model is told which site it was and can ask you to open it.

**Out of scope:** what a page sends by script or through images, native apps, the content of a form. See §7.

## 2. What I measured first

Throwaway scripts with Playwright 1.66.0 and headless Chromium 160, two local servers as "shop" and "hostile site" (2026-12-19). The guard used Chromium's debugging protocol (`Fetch.requestPaused`, documents only).

| The click leads to the hostile site through | Without guard | With guard |
|---|---|---|
| a link, a POST form, a `javascript:` link, a script | request arrives | **stopped before it leaves** |
| a redirect, two redirects, a redirected POST | arrives | **stopped at the redirect** |
| a timer 1 second later, or while you read a prompt | arrives | **stopped** |
| a new window or tab | arrives, Ghost closes the tab afterwards | arrives. With Chromium's switch `--block-new-web-contents`: **no window, no request** |
| a link that loads into a frame of the page | arrives | arrives (§7) |

- Playwright's own routing doesn't see redirects. The protocol does, so the guard uses the protocol.
- A stopped navigation is answered with "no content" (204): the page stays as it was.
- Cost: no clear difference for a click, or for a page with 60 frames (median about 1.3 s with and without).
- **Separate script area:** a script that swaps the element in today's call fooled `evaluate` but not the same question asked in Playwright's isolated world. The page didn't notice the call, and the protocol says which world a message comes from.

Not tried yet: the guard together with Ghost's filter proxy, frames in their own process, real websites. The developer checks the first two before building (§5).

## 3. Part 1: Ghost's checks in a separate script area (D38)

Chromium can run a script next to a page so that both see the same elements, but not each other's variables and functions. Browser extensions work this way. Playwright offers it as `selectors.register(..., content_script=True)`.

- `probe.js` moves there, with both of its functions: the element facts and the password check (`secrets()`).
- Ghost accepts an answer only if the protocol says it comes from that area. This replaces the secret value from A79.
- The protections against a page that replaces built-in functions are then unnecessary. They are removed **only where a test proves it**, so the file gets shorter and easier to check.
- Closed components (A74) are still asked of the browser. Ghost's hook in the page's `attachShadow` goes away.

## 4. Part 2: the guard (D39–D41)

**The rule, for the main window and at any time, not only during a click:**

> The window may only go to a site you approved in this task, or, for one click, to the site named in the prompt you approved.

| Case | What happens |
|---|---|
| `browser.open`, `follow_link` | The site counts as approved, as today (D27). Redirects to another site are now stopped **before** the request |
| A click whose prompt names a site (link or form) | That site is allowed for this click only, until the next browser action |
| A click whose prompt names no site | Only approved sites |
| A page that moves by itself | Only approved sites, also while a prompt is open |
| A new window or tab | Never opened. The model is told to use `follow_link` |
| Right site, but another address than the prompt said | Allowed, and **shown in the result and the record**: "the prompt said /next, the browser opened /buy" (D41) |

- Sites are compared as today: the host without a leading `www.`.
- **After a stop** the tool reports `denied`, names the site and the start of the address as today, never the rest, and the audit log records it. To go there, the model calls `browser.open`, and you are asked.
- **Fail closed:** without a working guard the browser doesn't start. If the guard fails later, the pending navigation stays stopped and the browser is closed.
- The code sits in `session.py`. The rule itself is a small pure function in `security/browser.py`, so it can be tested without a browser.

## 5. Steps

1. **Check the assumptions** that §2 left open: the guard with the filter proxy and https, frames in their own process, guard after moving between sites, Ctrl+C while a navigation is held. If one fails, stop and report.
2. Part 1, with every existing browser test green before going on.
3. Part 2.
4. Docs, then the architect's review.

## 6. Tests

- **The guard alone:** the known tricks run with the probe's check switched off, so that only the guard can stop them. The test asks the server whether a request arrived, not the page.
- **The probe alone:** every A81 variant, and pages that replace built-in functions.
- **Ordinary use:** links, GET and POST forms, a same-site redirect, `www.`, single-page apps, a form that sends to another site you approved in the prompt, going back.
- **Failure:** the guard stops answering, the browser crashes, Ctrl+C during a held navigation: no request leaves and the profile is deleted.
- As always, each rule is removed once to see its test fail.
- **Real websites:** only the orchestrator and the owner (D25): a search page, a shop, a login that moves to another site.

**Owner's acceptance:** a short task on two sites you use; a link to another site is stopped and opens after your `y`; one practice page that lies about its link.

## 7. What it will not stop (to be documented)

- **Data sent without leaving the page:** scripts, images and a link's `ping` can contact any public https site. The proxy still limits these to https and public addresses.
- **Other data to the right site:** the guard checks where, not what (A64).
- **Another address on the same site:** shown to you afterwards, not stopped (D41).
- **Frames inside the page** may load other sites, as adverts do. Ghost doesn't show their text to the model.
- **Links to programs** such as `ms-settings:` send no web request, so the guard doesn't see them. The prompt's check refuses the ones it recognises.

**What you will notice:**

- Logins or payments that pass through other sites stop at each new site and need your `y`. If the data was sent by POST, that step can fail and has to be done by hand.
- The rule also applies to you when you click in Ghost's window.

## 8. Decisions for the owner to approve

| # | Decision | Alternative rejected |
|---|---|---|
| D38 | **Ghost's page checks run in Chromium's isolated world** | Repairing each trick one by one: this was needed in round after round |
| D39 | **Ghost's window can only go to sites you approved,** at any time, stopped before the request leaves | Only during a click: a timer or a redirect a moment later would get through |
| D40 | **No new windows or tabs at all** | Opening and closing them, as today: the request has already left by then |
| D41 | **Another address on the same approved site is reported, not stopped** | Stopping it: safer, but many normal forms send by script and then move to a page like `/thanks`, and would break |

## 9. Docs

PROJECT_BRAIN (limitations: A81, redirects, new windows), ROADMAP, DECISIONS (D38–D41), ARCHITECTURE, LEARNING_GUIDE (isolated worlds, "check the effect, not the prediction", interview questions), an owner's acceptance script. The orchestrator updates CLAUDE.md.
