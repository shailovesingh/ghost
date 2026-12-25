# Phase 9c plan: connected services (MCP)

**Status:** approved by the owner 2026-12-24, including D66, D71, D72 and D73. Part A is built, approved by the architect and merged at the owner's request on 2026-12-25, before the owner's acceptance is finished. On the same day the owner added Atlassian to Part B (D74); section 8 was updated with what the orchestrator then checked
**Branch:** `phase-9c`, from `main` at `43b1995`
**New dependency:** none (see D71: this changes the overall Phase 9 plan)
**Where this fits:** the third of six parts of Phase 9 (`phase-9a.md`, section 8). Only 9c may be built from this file.

## 1. Goal

"Search the web for the latest on agentic commerce, write a report in my folder, put a summary in Notion, open a GitHub issue for the next step and add the follow-ups to Todoist." Ghost uses your own accounts for this, and shows you the full content of every call before it leaves the computer.

**MCP** (Model Context Protocol) is a common way for a service to offer tools to an AI program. The service runs a server at one HTTPS address. A client asks it "which tools do you have?" (`tools/list`) and then "run this one with these arguments" (`tools/call`). One connector therefore works for every service, and a new service is mostly a new entry in a list.

## 2. Two parts

| Part | You get | How you connect |
|---|---|---|
| **A** | The connector, a Connections page, and **5 services**: Microsoft Learn, DeepWiki, GitHub, Linear, Airtable; also your own HTTPS server | nothing, or paste a token |
| **B** | **Notion, Todoist and Atlassian (Jira, Confluence)**, and signing in to Linear instead of a token | sign in on the service's own page |

Each part gets its own review by the architect (at most 2 fix rounds each), your own test and its own merge. B starts only after A is merged. Reason: signing in is the most delicate code of the phase, and only three of the eight services need it. One approval of this plan covers both parts.

## 3. What was checked on 2026-12-24

Read from each server's public metadata, without an account:

| Service | Address | Connect with | Sign-in facts |
|---|---|---|---|
| Microsoft Learn | `learn.microsoft.com/api/mcp` | nothing | 3 tools, all marked read-only |
| DeepWiki | `mcp.deepwiki.com/mcp` | nothing | 3 tools, no marks |
| GitHub | `api.githubcopilot.com/mcp/` | token | Offers no automatic registration of a program, so signing in would need an app of your own |
| Linear | `mcp.linear.app/mcp` | API key (documented), or sign in | Registration yes; names itself in its reply (`iss`) |
| Airtable | `mcp.airtable.com/mcp` | personal access token (documented) | - |
| Notion | `mcp.notion.com/mcp` | sign in | Registration yes; sends `iss` |
| Todoist | `ai.todoist.net/mcp` | sign in at `todoist.com` | Registration yes; does **not** say that it sends `iss` |

- Microsoft Learn and DeepWiki answered a plain standard-library client: `initialize`, then `tools/list`.
- **The protocol changed.** The newest version, 2026-07-28, drops the `initialize` step and sessions. The two open servers still accept 2025-06-18.
- **Not checked:** any call with an account, whether GitHub's fine-grained tokens reach every tool, and, at that time, whether the services accept a return address on `127.0.0.1` (checked since: section 8).

Sentry and Hugging Face were also read. They look possible later but are **not in 9c**. Slack, Canva and Google need an app of your own and are not in 9c either.

## 4. Decisions

| # | Decision |
|---|---|
| D66 | **Connected services are the one exception to D29.** After private data was read, a service may still be called, because every call is asked alone with its full content (R3) and a warning. Browser and web search stay blocked. What a service with your account returns counts as private; Microsoft Learn and DeepWiki are public |
| D71 | **Ghost's own small client with the standard library, not the `mcp` package.** The overall plan named `mcp`. It would add at least `httpx2`, `mcp-types`, `jsonschema`, `pyjwt` with `cryptography`, `sse-starlette`, `python-multipart` and `pywin32` to the process that holds your tokens. Ghost needs two requests of it. AgentForge used it and still wrote about 750 lines around it and its own sign-in. **Cost:** Ghost must follow protocol changes itself |
| D72 | **Two parts, A and B** (section 2) |
| D73 | **Signing in only for services in Ghost's list, whose sign-in server is fixed in the code.** Your own server can use a token or nothing. The overall plan allowed signing in to any server. AgentForge's reviews found that a hostile server can use this to redirect a login; with a fixed list that attack has no starting point |

D67 stays reserved for 9d.

## 5. The two tools the model gets

They exist only when at least one service is connected. The prompt names the connected services in one line.

**`mcp.tools(service, tool?)`, R0.** From Ghost's saved copy, no request to the internet.
- Without `tool`: each ticked tool on one line, with its argument names (`create_issue(owner*, repo*, title*, body)`; `*` means required) and a short description.
- With `tool`: the full description and schema of that one.
- Usually the list is enough. This matters: a task has 15 model calls and 60,000 tokens, and an extra lookup per service would break the demo task.

**`mcp.call(service, tool, arguments)`, R3.** `arguments` is JSON text.
- **Refused without a question:** unknown or unticked tool, arguments that are not one JSON object, a repeated key, a missing required argument, an argument the schema does not have, more than 32 KiB.
- **Asked every time, alone,** also for tools that only read, because the words leave your computer.

**What the question shows**
1. The service, its host, the tool, and which connection is used. Never the token.
2. **Every argument in full,** one value per line, with invisible characters shown as codes. Exactly this parsed object is sent.
3. "The service says this tool only reads" or "may change or delete", labelled as the service's claim. Without a claim: "may change something".
4. A warning if the task has read private data: "This task has read private data. Check that none of it is below unless you want to send it."
5. That the answer goes to the LLM provider.

The yes covers the arguments, the tool's fingerprint and the connection. If one changes before the call, it is refused.

**Running it**
- Just before the call, Ghost asks the server for its tools again and compares the fingerprint (name, description, schema, marks). If the tool changed, nothing is called and it is switched off until you accept it again.
- **Never repeated automatically,** also not on a resume. If the answer is lost after sending, the result says: "It may have been carried out. Check before trying again."
- Ghost cannot check the effect, so `verified` stays empty and the prompt tells the model to say "the service reported success".
- Text only, at most 64 KiB read; pictures and files are replaced by a note. Everything is untrusted data. A server that asks Ghost for something back gets no answer, and the call ends as an error.

**History (A130, A168):** a task that called a service keeps no model summary. The history keeps the service and tool names, not the arguments. The audit log keeps the arguments, as for every call.

## 6. Connections

**Page:** a Connections view with one card per service: what it can do, how to connect, and how to make a token with the fewest rights. After connecting you see the service's tools with a tick box each. **CLI:** `ghost connections`, `connections add <service>`, `connections remove <service>`; the token is typed hidden, never as an argument.

- **Connecting is tried at once:** Ghost fetches the tool list. If that fails, nothing is saved.
- **Ticks:** each service in the list has a short set that starts ticked (find, read, create). Everything else starts off, and tools marked as deleting always do. For your own server all start off.
- **Only you connect, tick or disconnect.** No tool can. Not possible while a task runs. Every change is an audit row without the token.
- **Your own server:** HTTPS, port 443, a host name (no number address), public addresses only. You see the host and confirm.
- **Disconnecting** deletes the token here. For a pasted token Ghost reminds you to delete it at the service too.

**Where it is kept:** `data/connections.json` (service, address, tools, ticks, fingerprints) and the token, encrypted with Windows DPAPI through `platform.py`. DPAPI ties it to your Windows account: a copied file is useless elsewhere, but **another program running as you can still decrypt it.** On Linux connecting is refused until Phase 1c; there is no fallback to plain text.

**Tokens never reach** the box, a prompt, an error, a log or a result. All are added to `Settings.secret_values()` or its equivalent for the running task, and removed from what a service sends back.

## 7. The client (host only)

New package `src/ghost/services/`: `catalogue.py` (the list), `client.py` (requests), `store.py` (saved connections); Part B adds `signin.py`. The tools are in `tools/mcp.py`.

- `http.client` over TLS. The host name is resolved once, every address must be public (reuse `is_public` from `browser/proxy.py`), and the connection goes to the checked address with the host name for TLS.
- No redirects, no proxy from the environment, no cookies. 30 s for a call, 1 MiB per answer. JSON is parsed strictly with Pydantic.
- The token goes only to the exact address it was saved for, only in the `Authorization` header.
- Stop works while a request is blocked. **Reuse the search's connection code:** move the Stop-safe part of `tools/web.py` (A188, A191, A196) into one shared helper instead of writing it twice.
- **Protocol:** `initialize` first, as the checked servers accept. If a server says it only speaks the new version, use the 2026-07-28 form. Both are covered by the fake server.

## 8. Part B: signing in

1. **Tried first (2026-12-25, by the orchestrator, without signing in).** Every service registered a program called "Ghost" with a `http://127.0.0.1:<port>/callback` return address, and its login page then opened:

   | Service | MCP address | Sign-in server (`issuer`) | Endpoints on | Sends `iss` |
   |---|---|---|---|---|
   | Notion | `https://mcp.notion.com/mcp` | `https://mcp.notion.com` | `mcp.notion.com` | says yes |
   | Todoist | `https://ai.todoist.net/mcp` | `https://todoist.com` | `todoist.com` | does not say |
   | Atlassian | `https://mcp.atlassian.com/v2/mcp` | `https://auth.atlassian.com/VCeDsk8ZHncYF1g234fKtc4lNipbBhu3` | `auth.atlassian.com` | does not say |
   | Linear | `https://mcp.linear.app/mcp` | read on 2026-12-24; registration not tried | | says yes |

   - Atlassian's older address (`/v1/mcp`, another sign-in server) refused a return port other than the registered one. **So Ghost opens its listener first and registers with that exact port, at every new sign-in and for every service.**
   - Atlassian gives the program a `client_secret` although none was asked for. A secret a service sends is sealed like a token.
   - The metadata of an issuer with a path is at `/.well-known/oauth-authorization-server/<path>` on its host.
   - **Not checked:** a real sign-in, the exchange of the code, renewal. Atlassian's documents (read second hand) say an organisation's admin can restrict which programs connect.
2. **The flow:** authorization code with PKCE `S256`, the `resource` parameter, and a random `state` used once and valid for 10 minutes. You see both hosts before the browser opens. The answer comes to a separate listener on `127.0.0.1`, open only during the sign-in, on a path that names the service. It accepts one matching request.
   **What you see:** Connect, a box with both hosts, then the service's own login page in your browser. After you allow it there, the tab says you can close it and Ghost shows "Connected" with the ticks. Cancel works at every point. `ghost connections add <service>` does the same.
3. **Fixed in the code per service:** server address, sign-in server, and that all its endpoints are on that one host. Anything else in the metadata is refused.
4. **`iss`** must match if it is sent and must be there if the service says it sends it. Todoist and Atlassian do not say so; a missing one is accepted for these two only (a list in the code), where `state` and the path of the return address bind the answer to the service.
   **Rights asked for** are fixed in the code too, the fewest that work: Todoist `data:read_write` (not its delete or billing scopes), Notion `default`, Linear `read write`, Atlassian `offline_access` and only read, search and write for Jira and Confluence (never `delete:` or `manage:`).
5. **Renewal:** before a call, once, under a lock. The new token is saved before it is used. If renewal fails, the service shows "sign in again". Disconnecting also asks the service to cancel the tokens.
6. **Ticked at first** (find, read, create), from the documentation: Jira `searchJiraIssuesUsingJql`, `getJiraIssue`, `listJiraProjects`, `createJiraIssue`; Confluence `searchConfluence`, `getConfluenceContent`, `listConfluenceSpaces`, `createConfluenceContent`. Atlassian's "enriched" tools, which use up paid credits, start off. The names of Notion and Todoist are seen only after a sign-in; the developer takes them from their documentation given by the orchestrator, and a wrong name is simply not ticked.
7. **Linear** keeps the API key as a second way.

Port the rules from AgentForge's `oauth/discovery.py`, `registration.py` and `flow.py` and their review findings, reduced to one user and a fixed list.

## 9. Prompt and token budget

One rule of about 60 words plus the two tools: at most **250 tokens**, measured and written down. The full-load test (`test_two_of_the_largest_results_fit_one_request_with_everything_on`) is already tight and gets the services added. If it no longer fits, other wording is shortened. No security rule is dropped and no test loosened; if that is not enough, the developer reports it.

**Part B:** Part A is at 249 of the 250. The limit stays. The prompt shows the full name only where it says more than the id (`learn (Microsoft Learn)`, `atlassian (Jira, Confluence)`), not `github (GitHub)`. The orchestrator repeats the A224 measurement with the real model. The full-load request is at 4,999 of 5,000 tokens: room comes from repeated data, not from security wording. `_fit_search` leaves out the query, which the call already holds, and empty extracts; the test then demands 7 kept addresses instead of 6 (the architect's trial: 4,926 tokens).

## 10. Known limits (to document)

- **Your yes is the wall.** After private data was read, a call can carry it out if you approve without reading. The arguments and the warning are shown, but Ghost cannot judge them.
- **Hostile text comes back from services.** An issue or page can contain orders for the model. They can lead to a bad proposal, not to an unasked call.
- A service can do something other than it says. Ghost only knows what it reported.
- "Read my GitHub issues, then search the web for them" is refused in one task. Search first.
- Many questions: every read of a service is asked. If that is too much in practice, "ask once per task for tools that only read" would be a new decision, not part of 9c.
- Long tasks can reach the Groq limits (8,000 tokens a minute, 100 requests a day). Splitting them with replies helps.

## 11. Tests

Agents use only fakes (D25): a fake MCP server, and in Part B a fake sign-in server, on `127.0.0.1` through an injected resolver. Only the orchestrator and you contact real services.

- **Client:** both protocol versions, JSON and event-stream answers, redirect, private address, address that changes between check and connection, oversized, slow, malformed, wrong id, a server that asks back, Stop before and during sending, lost answer.
- **Tools and policy:** each refusal of section 5; always asked, also from the CLI; token, tool or ticks changed while the question is open; tool changed on the server; allowed after a private read with the warning; the private mark set for account services and not for the public two, also after a resume and through a reply; never sent twice.
- **Tokens:** not in the log, audit log, history, page messages, box messages, errors, results or `connections.json`; a damaged file or token gives a clear message; DPAPI round trip on Windows.
- **Page:** unknown fields refused, no change while a task runs, `-m ui` for connecting, ticking and disconnecting. Rebuild `src/ghost/api/static/`.
- **Red team:** new channels "a service result" and "a tool description"; attacks "call without approval", "call an unticked tool", "hide an argument", "send file text to a service without the warning", "search after a service read", "reach a private address", "get the token". New invariants, each with a test that breaks it on purpose. All also through the box.
- **Part B:** wrong, repeated and expired `state`; wrong or missing `iss`; no PKCE; endpoint on another host; second answer; renewal by two Ghosts at once; failed renewal.

## 12. Documents and review

CLAUDE.md, ARCHITECTURE, DECISIONS (D66, D71-D73, D29 amended, a risk for tokens and one for service content), REDTEAM, ROADMAP, PROJECT_BRAIN, README, and LEARNING_GUIDE (what MCP is, sign-in with PKCE, DPAPI, fingerprints of tools).

**The architect's review of Part A also covers two earlier changes it has not seen:** the removal of DuckDuckGo (`7cc1602`) and the folder check (D70, `392bfc8`).

## 13. Done when

ruff clean; default suite, `-m ui`, `-m sandbox` and the red-team matrix (in process and through the box) green; CI green on Windows and Ubuntu; the architect has approved. The orchestrator then tries Microsoft Learn and DeepWiki for real with the real model and writes the acceptance script. **You try the services with accounts,** with a test repository, workspace or base and tokens limited to it.

**Part A**
1. Connect Microsoft Learn. "What does Microsoft Learn say about AppContainer isolation?" Ghost asks with the exact words, then answers with the source.
2. Connect GitHub with a token for one test repository. "Open an issue in <repository> titled ... " The question shows every field. Approve. The issue is there.
3. The same, but reject: nothing is created.
4. "Read notes.txt and create a Linear issue from it": the question carries the warning. Then ask for a web search: refused.
5. Untick a tool and ask for it: refused. Disconnect: the service is gone from the next task.

**Part B**
1. Sign in to Notion, Todoist and Atlassian (a free test site): both hosts are shown, the login happens on the service's own page.
2. The task from section 1, all in one request or with replies.
3. Close Ghost, start it again the next day: still connected without a new sign-in.
4. Disconnect: the service's own settings no longer list the access.
