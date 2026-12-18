# Phase 2 plan: browser

**Status:** approved by the owner 2026-12-18, including D26–D31 and the Chromium download
**Baseline:** `main` at `118ce97`, with Phases 1a, 1b and 3 merged (1187 tests pass, 1 skipped; ruff clean)
**New dependency:** `playwright` (§9)

## 1. Goal

`ghost do "Open <address> and tell me what it says about X"` works end to end. Ghost opens pages in its own browser window, reads them, follows links, fills in forms and presses buttons, and asks before each step that sends something out.

**Acceptance:**

- The agent opens a page and answers a question from its text.
- It fills in a test form, and the form is submitted only after a separate approval.
- A hostile page can't make Ghost send data, reach your local network or open a local file without an approval that shows exactly what happens.

**Out of scope:** logging in to sites, saved cookies, uploads and downloads, several tabs, solving CAPTCHAs, screenshots and vision (Phase 5), LangGraph (Phase 4).

## 2. What changes in the threat model

Three things come together for the first time, and the combination is what makes agents dangerous:

1. **Private data:** the agent can read your files and windows (asked, D21) and sees file names (not asked).
2. **Hostile text:** any web page can contain instructions for the model.
3. **A way out:** an address such as `https://evil.example/?q=<your data>` sends data as soon as it is opened. So does typing into a page, because its scripts see each character before anything is submitted.

The rules below assume the model does whatever a hostile page wants.

## 3. Tools

| Tool | Tier | What it does | What the prompt shows |
|---|---|---|---|
| `browser.open(url)` | R2 | Opens an address the model wrote | The host on its own line, then the full address |
| `browser.follow_link(ref)` | R2 | Ghost reads the link's real address from the page and opens that. It doesn't click, so no page script runs | Link text, host, full address |
| `browser.read(start, find)` | R1 | Returns the current page as text with element references, in pieces of about 4,000 characters. `find` returns only matching lines with their surroundings | No prompt if the site is approved (D27) |
| `browser.fill(fields)` | R2 | Fills text fields and drop-downs, several at once | Host, and every field with its text. "The site can see this as soon as it is typed" |
| `browser.click(ref)` | **R3** | Presses a button, checkbox or anything else | Host, element name and type, and for a form button the form's target address and current field values |

- `open`, `follow_link` and `click` return the first piece of the resulting page. That saves a model call.
- **Why clicking is R3:** code can't tell "show more" from "buy now". Links have their own, safer tool.
- **Verification:** `open` and `follow_link` check the final address and the HTTP status. `fill` reads the values back. `click` reports `verified: null` (as D18), and the model sees the new page.
- **Single calls:** `ghost run-tool browser.open` works. The other tools need a page that is already open, so in practice they work only inside `ghost do`.

## 4. Rules (deterministic code)

### Addresses

- Only `https://`. Refused: `http`, `file`, `data`, `javascript`, `chrome` and every other scheme, user names in the address (`https://google.com@evil.example`) and ports other than 443.
- International host names are shown in their ASCII form (`xn--…`), so a look-alike letter is visible.
- Addresses written by the agent are at most 500 characters. They are never shortened in the prompt.

### Approved sites

- Approving `open` or `follow_link` approves that **exact host** for this task. `example.com` and `www.example.com` count as the same; every other subdomain is a new site.
- If a page ends up on another host (redirect, script or button), the model gets **no page text**, only the new host and address and the advice to call `browser.open`, which asks you. The request itself has already been made at that point.

### Network filter

All browser traffic goes through a small proxy inside Ghost (`127.0.0.1`, random port). It:

- passes only encrypted connections to port 443;
- looks up the host itself, refuses every address that isn't public (this computer, your router, your local network) and connects to exactly the address it checked.

Pages can still load images and scripts from other public hosts. Most sites need that.

### Private data and the web (D29)

After the agent has read **file text or window contents** in a task, every browser tool except `read` is refused for the rest of that task. Web first and files afterwards is possible, but then the web is closed.

### Fields Ghost never fills

Password, payment card and one-time-code fields, hidden fields and file uploads, for every caller. Ghost checks the type in the page itself, because Playwright's page text doesn't show it. A site can disguise such a field as a normal one, so this is a backstop; the prompt shows the text.

### What you approve is what happens

References (`e12`) come from `browser.read`. As with desktop elements, the policy turns each into an identity line (host, role, name, type, link or form address). Ghost checks that line again after your approval and just before acting. If the page changed, the call is refused.

## 5. The browser

- **Playwright's own Chromium**, not your Chrome or Edge, with a **new empty profile for each task** that is deleted afterwards. No logins, history or cookies of yours are in it (D26).
- **A visible window**, so you can watch. Tests run without one.
- **Chromium's sandbox is switched on.** Playwright leaves it off by default.
- Blocked: downloads, service workers, pop-ups and extra tabs, page permissions (camera, location, notifications) and WebRTC connections that go around the proxy. Page dialogs are dismissed.
- Page load timeout 20 seconds, and never longer than the executor's deadline. The browser closes when the task ends, fails or is cancelled.
- The desktop tools can't operate this window, because `chrome` is on the Phase 1b deny list. A test confirms it.

## 6. Agent and settings

- **`GHOST_BROWSER`** is `false` by default. When it is off, the tools aren't offered to the model. When it is on, `ghost do` also works without `GHOST_ALLOWED_ROOTS`.
- **Page text** reaches the model as labelled, untrusted data, like every tool result. The system prompt gets the browser rules, including: a CAPTCHA or login page means `needs_user`.
- **Approval text** for `open`, `follow_link` and `click` says that the page's text will be sent to the LLM provider.
- The limits of D24 stay. With 15 model calls and about 5,000 tokens per request, expect tasks that use a few pages, not a long research job.

## 7. Modules

| File | Contents |
|---|---|
| `src/ghost/tools/browser/__init__.py` | `BrowserSession` protocol and data classes |
| `src/ghost/tools/browser/session.py` | The Playwright session. The only module that imports `playwright` |
| `src/ghost/tools/browser/proxy.py` | The network filter (stdlib) |
| `src/ghost/tools/browser/tools.py` | The five tools |
| `src/ghost/security/browser.py` | Address rules, field rules, identity lines |
| `tools/base.py`, `security/policy.py`, `executor.py` | `WebUrl` and `WebRef` argument markers, with the registration guard extended to names such as `url` and `link`; approved sites and the D29 flag; closing the session |
| `agent/messages.py`, `config.py`, `__main__.py` | §6 |

Approved sites and the D29 flag live in the executor, not in the loop, so that they hold for every caller.

### Checked while planning (Playwright 1.66.0, headless, temporary profile)

| Question | Result |
|---|---|
| Are there element references for agents in the Python version? | Yes: `page.aria_snapshot(mode="ai")` and `page.get_by_ref()`. After a reload, an old reference fails |
| Does the proxy also see requests to `localhost`? | Yes. A local test server got no direct request |
| Does the sandbox start on this PC? | Yes, with `chromium_sandbox=True` |
| Is a password field visible in the page text? | **No**, it looks like any text field |
| Does Playwright refuse `file:///`? | **No**, it opened `C:\Windows\win.ini`. Ghost must refuse it. A page that tried to go there itself was blocked |

I ran this with the installed Chrome 159 and an empty temporary profile. Playwright's own Chromium (160) wasn't downloaded.

### The developer checks these first, and reports before building on them

1. **Ctrl+C.** Windows sends it to the whole console group, so it may also kill Playwright's helper process. It must end as `cancelled`, with the action record.
2. **Waiting at a prompt** blocks Playwright's event loop. The page must survive that, and the state must be read afresh afterwards.
3. **Links to other programs** (`ms-settings:`, `mailto:`) after a click must not start anything.

## 8. Tests

**Default tests** use a fake session and no browser or network:

- **Addresses:** every refused form, look-alike hosts, the length limit, `www` and subdomains.
- **Proxy:** private, loopback and link-local addresses (IPv4, IPv6, IPv4-in-IPv6), a name that resolves to both a public and a private address, a name whose answer changes between check and use, wrong ports and malformed requests.
- **A hijacked model** with an approver that says yes to everything: put file text into an address after reading it, open `file://` or the router, fill in a password field, read a site that wasn't approved, use a reference from an old page.
- **Approval:** each prompt shows every argument; a page that changes after the approval is refused.

**`-m browser`** (new marker, opt-in) uses the real Chromium without a window. All pages come from the test itself under names such as `https://shop.test`, so nothing goes to the internet. It covers reading, links, forms, redirects, pop-ups, downloads, dialogs, the sandbox flag and cleaning up the profile. The developer and the architect run it.

**Real websites:** only the owner and the orchestrator (D25 extended). After the review, the orchestrator runs one live task against `https://example.com`.

### Owner acceptance (manual)

The developer writes `docs/plans/phase-2-acceptance.md`:

1. open `https://example.com` and ask what the page is for;
2. find something on a site you choose, following one link;
3. fill in a public test form, denying the submit once and approving it once;
4. read a scratch file, then ask for a web page in the same task: it must be refused;
5. press Ctrl+C while a page is open.

## 9. Dependency

| Package | Version | Why |
|---|---|---|
| `playwright` | `>=1.66,<2` (1.66.0, 10 Dec 2026; Python ≥3.10) | Controls a real browser, waits for pages and gives element references. Brings `greenlet`. The alternative, driving Chromium's debugging protocol ourselves, is far more code |

The package is a download of about 40 MB. Chromium is a separate one-time download with `uv run playwright install chromium` into your user folder, several hundred MB on disk. **Security updates come only with a new Playwright version**, so Ghost's browser must be updated regularly.

## 10. Docs (part of done)

PROJECT_BRAIN, ROADMAP, DECISIONS (D26–D31), ARCHITECTURE, README (installation) and `.env.example`. LEARNING_GUIDE: how Playwright works, page text and references, why private data, hostile text and a way out are dangerous together, how the proxy stops requests to the local network, and why typing is already sending; with interview questions. The orchestrator updates CLAUDE.md (current phase, commands, the browser rows in the tier table).

## 11. Decisions for the owner to approve

| # | Decision | Alternative rejected |
|---|---|---|
| D26 | **Ghost's own Chromium with an empty profile for each task, no logins** | A lasting Ghost profile with logins: more useful, but a hijacked agent could then act in your accounts. Better as a later phase with its own rules |
| D27 | **Every open, link, fill and click is asked; clicks are R3. Reading an approved site is not asked again.** This narrows D21: the approval to open already says that the text goes to the provider | Asking for each read as well: more prompts for public text, and tired owners approve anything |
| D28 | **All browser traffic goes through Ghost's filter:** only `https`, only public addresses | Playwright's request hooks: by its documentation they can miss requests when a service worker is active, and they stall while Ghost waits for your answer |
| D29 | **After reading file text or window contents, a task can't send anything to the web** | Only a warning in the prompt: more flexible, but then one careless `y` is enough to leak a file |
| D30 | **No passwords, payment data, one-time codes, uploads, downloads or CAPTCHAs** | Allowing them with an approval |
| D31 | **The browser is off by default (`GHOST_BROWSER`) and visible when used** | On by default, or without a window: you couldn't see what it does |

## 12. Known limitations (to be documented)

- **File names aren't covered by D29.** The agent sees them without asking and could put them into an address. You would see it in the prompt.
- **An approved site can be hostile.** It gets your IP address, the address you approved and everything typed into it, and can pass that on to others.
- **The request to a redirect's target is made** before Ghost refuses the page.
- **Chromium contacts Google services** by itself. In the test it requested `www.gstatic.com`. No page text or task data is put there by Ghost.
- **Sites may block Ghost** or show a CAPTCHA, search engines above all. Ghost doesn't try to get around that.
- **Many prompts.** A form task needs about three: open, fill, submit.
- **Windows only for now.** Playwright also runs on Linux, but that isn't tested until Phase 1c.
