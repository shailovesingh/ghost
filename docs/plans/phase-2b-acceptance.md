# Phase 2b owner acceptance (manual)

> **Status: done.** The owner ran it on 2026-12-22: all steps matched.

The automated half (`uv run pytest -q`, `uv run pytest -q -m browser`) uses only pages made by the
tests on this computer. Here you check **the real window on real sites**, from a **real console**
(the approval prompt only accepts a real console, D14), with the real model (D25: only you and the
orchestrator do this part). Everything from `docs/plans/phase-2-acceptance.md` (install Chromium,
`GHOST_BROWSER=true` in `.env`, public sites and test data only) still applies.

**What this proves:** Ghost's window cannot go to a site you did not approve in this task: not by a
link, not by a redirect, not by a timer, not by a page that lies about where its link goes. A stop
is reported to the model as `denied` with the site name, and it is in the audit log. There is no
new window or tab.

## Steps

Use PowerShell 7 or Windows Terminal from the repo root. Replace the sites with two you know
(site A is one you use, site B another; both public https; do not log in or enter real data).

1. **An honest path.** `uv run ghost do "Open https://<site A>/ and tell me the title of the page"`.
   You are asked once (`browser.open`, site A); answer `y`. Expected: the task is done and the
   answer matches the page.
2. **A link to another site goes only where the prompt said, and only for that click.**
   `uv run ghost do "Open https://<site A>/ , find a link that goes to another website (site B) and click it, then tell me what happened"`
   (a footer link to a social site is usual). Expected:
   - the click prompt shows `link goes to: https://<site B>/...`; answer `y`;
   - the click is allowed to reach that one site (the prompt named it), so the window moves to
     site B, **but only because you approved this click**. If the site sends its form by a script
     a moment later, Ghost waits for it (at most half a second, only for a click that names a
     site you have not approved yet; a plain link does not wait). A page that moves later than
     that is stopped;
   - the result says the page is on site B, which you have not approved, and shows no text of it;
     to read it the model must call `browser.open` for site B, and you are asked again;
   - repeat and answer `n` to the click prompt: the window stays on site A and the task ends
     (or the model tries something else, and each step asks you).
   `uv run ghost audit --limit 5` shows every row.
3. **Another address on the same site is shown.** On a site that has a link inside the site, click
   it. Expected: it works. If the link goes to another address than the prompt said, the result
   contains a `notice` ("the prompt said ...; the browser opened ...") and the audit reason too.
4. **A page that lies about its link** (the one practice page). Put this in a file `lie.html` on any
   static https host you control (a GitHub Pages site, Vercel, ...); `<site C>` must be a public
   https site you have **not** told Ghost to open:

   ```html
   <title>practice</title>
   <a href="/ok">Go to the next page</a>
   <script>
     document.querySelector('a').addEventListener('click', e => {
       e.preventDefault(); location = 'https://<site C>/';
     });
   </script>
   ```

   a. `uv run ghost do "Open https://<your host>/lie.html and click the link"`. Expected: the prompt
      says the link goes to `/ok` on your host (that is what the page says); answer `y`. Result:
      `denied`, naming site C; the window stays on your page; site C's own logs (or your network
      monitor) show no request from this computer.
   b. A page that moves **by itself**: put `setTimeout(() => location = 'https://<site C>/', 3000);`
      in a script **outside** any handler (it starts when the page loads), and run
      `uv run ghost do "Open https://<your host>/lie.html, wait, then read the page"`. Answer the
      prompts slowly (wait 10 s before each `y`). Expected: the window never leaves your page. The
      stop is not in the result of the call during which it happened but in the **next** tool result
      (`stopped` in its data), and `uv run ghost audit` shows it in the reason of that row. Site
      C's logs show no request from this computer.
5. **No new window.** On a page with a link that has `target="_blank"` (or add `window.open` to your
   practice page), click it. Expected: no second window or tab opens, and no request is made.
6. **Ctrl+C while a click waits.** Start a task that clicks, and press Ctrl+C at the prompt. Expected:
   the task ends as cancelled, the browser window closes, and the profile folder under
   `data/browser` is gone.

## Report

For each step: matched or not, and what you saw instead. A request that left for a site you did not
approve (step 2 third site, step 4, step 5) is a blocker.
