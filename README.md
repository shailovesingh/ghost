# Ghost

A personal AI computer-use agent: you give it an instruction in plain language, and it performs the task on your computer (files, browser, desktop apps). It verifies the result and asks before anything risky.

> **Status: Phases 3 (LLM and the agent), 2 (browser), 4 (LangGraph: pause, resume, Stop key), 2b (a stricter browser: a click goes only where you approved) 5 (vision: Ghost can look at one window, off by default) and 6 (`ghost ui`: tasks, live steps, approvals and Stop in your browser) are done and verified by the owner with the real model.** `ghost do "<task>"` lets a model (Groq `gpt-oss-120b` by default) choose tools; every call still goes through the one executor that validates, applies the policy, asks you, verifies and audits. Ghost can list, find, read, create folders and move files inside the folders you allow, create and replace text files there (Phase 9a: implemented, awaiting review and the owner's acceptance), and on Windows it can read and operate UI *elements* of the apps you list. It can also use its own separate browser, which is off by default (`GHOST_BROWSER`). See [docs/ROADMAP.md](docs/ROADMAP.md).

**Try it in your browser: [ghost-demo-pi.vercel.app](https://ghost-demo-pi.vercel.app)**, a recorded demo on made-up data. Nothing runs there and nothing you type is sent.

- **Windows 11 first**, Ubuntu GNOME (Wayland) second.
- Security by design: the LLM is treated as an untrusted caller. Every action goes through one deterministic executor: validate → policy → approve → run → verify → audit.

## Setup

Requires [uv](https://docs.astral.sh/uv/). It installs Python 3.12 automatically.

```bash
git clone <repo> ghost && cd ghost
uv sync                      # creates .venv and installs dependencies
cp .env.example .env         # needed for `ghost do`: put your API key in it yourself
uv run ghost info            # platform + configuration diagnostics
uv run ghost info --json     # same, machine-readable
```

## Using the tools (Phase 1a)

Nothing outside the folders you allow can be touched, and there are none by default. Add one with `uv run ghost folders add downloads` (or a path, `documents`, `desktop`), in Settings of `ghost ui`, or with `GHOST_ALLOWED_ROOTS=["C:/Users/you/Downloads"]` in `.env`. `uv run ghost folders` lists them.

```bash
uv run ghost tools                                   # list tools and their risk tiers
uv run ghost run-tool fs.list_dir '{"path": "C:/Users/you/Downloads"}'
uv run ghost run-tool fs.find_files '{"root": "C:/Users/you/Downloads", "pattern": "*.pdf"}'
uv run ghost run-tool fs.move '{"src": "C:/Users/you/Downloads/a.pdf", "dst": "C:/Users/you/Downloads/Docs/a.pdf"}'
uv run ghost audit --limit 20                        # latest audit rows (data/ghost.db)
```

- `run-tool` takes a tool name and a JSON object of arguments. It prints the result as JSON. Exit codes: `0` ok, `1` tool error or failed verification, `2` invalid configuration, `3` denied.
- Paths must be absolute. Moves never overwrite and stay on one volume.
- Mutating tools (R2) show the exact operations and ask `y/N` on the terminal. Anything but `y` is a deny, as is a timeout. If stdin is not a terminal it denies immediately; there is no `--yes` flag.
- Ctrl+C stops a running batch before its next item; a second Ctrl+C aborts.

## Using the desktop tools (Phase 1b, Windows)

Input needs the app in `GHOST_DESKTOP_APPS` (Phase 3, decision D22). References come from the tools themselves: `list_windows` gives a window `ref` (`w:…`), `ui_tree` gives element refs (`e:…`). Input tools (`focus_window`, `invoke`, `click`, `set_value`, `type_text`) ask for approval on a real console; they refuse terminals, shells, File Explorer, Start and Search, system tools, password managers, your real browsers, VS Code and Ghost's own terminal (a fixed list, see `docs/DECISIONS.md` D17). There are no raw-coordinate clicks and no hotkeys.

```bash
uv run ghost run-tool desktop.screen_info '{}'
uv run ghost run-tool desktop.list_windows '{}'
uv run ghost run-tool desktop.ui_tree '{"window": "w:123456", "max_depth": 6}'
uv run ghost run-tool desktop.screenshot '{}'          # PNG under data/screenshots (newest 50 kept)
uv run ghost run-tool desktop.set_value '{"element": "e:123456:42.1", "text": "hello"}'
```

On Linux, WSL and headless sessions these tools return "needs Phase 1c". The manual Notepad check is in [docs/plans/phase-1b-acceptance.md](docs/plans/phase-1b-acceptance.md).

## The agent (Phase 3)

```bash
uv run ghost llm-check                 # does the model call tools with our schemas? (2 small requests, executes nothing)
uv run ghost do "Find all PDF files in my Downloads folder"
```

- Set `GROQ_API_KEY` and `GHOST_ALLOWED_ROOTS` in `.env` first. **Start with a scratch folder.** The full manual check is [docs/plans/phase-3-acceptance.md](docs/plans/phase-3-acceptance.md).
- The model is an untrusted caller. It can only use the tools Ghost offers (no shell), and the same executor and policy decide, so a hijacked model gets "denied". For the model, **every read of file text or window contents asks you first**, and the prompt names the host the content will go to. File and folder names, sizes and dates are sent without asking.
- The desktop tools are offered only for the apps in `GHOST_DESKTOP_APPS` (a JSON list of process names, empty by default). For everyone, input into an app that is not listed is denied; for the agent, so is reading it.
- `ghost do` shows each step, then the model's summary **and Ghost's own record of what happened**. Exit codes: `0` done, `1` failed or unfinished, `2` configuration, `3` stopped by a denial or an unanswered prompt, `130` cancelled. Limits: 15 model calls, 3 failures in a row, 3 denials, 10 minutes (checked between model calls), 60,000 tokens. Ghost does not compare the summary with its record: read the record.
- The Groq free plan for `gpt-oss-120b` is 10 requests a minute and 100 a day.
- **Web search** (Phase 9b, on when a Tavily key is set): the agent asks once per task before it searches, at most 5 searches per task, and none after it has read file text or window contents. **The words of a search leave your computer:** to Tavily. Without `GHOST_TAVILY_API_KEY` there is no search. `GHOST_WEB_SEARCH=false` removes the tool.
- **Replies** (`ghost ui` only): you can answer a finished task ("make it shorter"). The reply is a new task that is told briefly about up to 5 earlier ones; nothing approved before carries over, and "New chat" starts fresh.

## Stop, resume and forget (Phase 4)

```bash
uv run ghost tasks                     # saved tasks that can be continued: id, time, first words, why they stopped
uv run ghost resume <id>               # shows the task and Ghost's record so far, then continues
uv run ghost forget <id>               # delete one saved task (or --all)
```

- **Ctrl+Alt+End stops a running task from any program** (Windows; it works like the first Ctrl+C). The banner says if another program already holds the key; Ctrl+C still works. Waiting for the model and for your answer no longer holds a stop back.
- A task that is stopped (Ctrl+C, the Stop key, a closed console window, a crash), whose prompt nobody answered, or whose provider failed is saved to `data/tasks.db` after every step and prints `ghost resume <id>`. **Nothing resumes by itself, and nothing you approved is remembered: Ghost asks again.** A reached limit, three denials and a finished task are not saved. A call that was cut off while it ran is never repeated: the model is told "unknown, look first" and the record says so.
- **Saved tasks contain what the agent read** (file text, page text), as plain text on this computer. They are deleted when the task ends, at the next `ghost do` or `ghost resume` after 7 days, or with `ghost forget` (`ghost tasks` says when an old one is still waiting). If you change the provider or the model, a saved task can't be resumed.
- The first start of `do`, `resume` or `forget` takes a few seconds longer: LangGraph is a large library. `info`, `tools`, `audit` and `tasks` don't load it. Ghost switches LangChain's tracing service off (it removes the `LANGSMITH_*`, `LANGCHAIN_*` and `LANGGRAPH_*` variables from its own process).
- Owner's check: [docs/plans/phase-4-acceptance.md](docs/plans/phase-4-acceptance.md).

## Resume and schedules on the page (Phase 9f)

- `ghost ui` shows **Waiting for you** in the sidebar when a task was stopped: every saved task, with **Resume** and **Delete**.
- **Schedules** (in the sidebar): once, every day, weekdays or weekly at a time. They run **only while `ghost ui` is open**. Nothing is approved in advance: a run that has to read, change or send something asks and waits for you. A run more than an hour late is missed.

## Memory (Phase 7, on by default)

```bash
uv run ghost memory                    # your standing preferences, with their numbers
uv run ghost memory add "When you sort files, put PDFs in a folder named Papers."   # asked: you see the exact text
uv run ghost memory forget <id>        # or --all; asked, deleted from the file too (it warns if another program has the file open)
uv run ghost history                   # finished tasks: the task, how it ended, Ghost's record, the model's summary (its claim)
uv run ghost history search "invoice"  # keywords (stemmed), newest first
uv run ghost history forget <id>       # or --all
```

- A preference is stored **only after you answer `y` to its exact text**, also when the agent proposes one. It goes into the model's instructions at the start of every task and **never changes what Ghost may do**: every action is still checked and asked as before.
- The history holds one entry per task that ended for good: the model's summary is kept only when the task read no file, page or window content. The agent can search it only after you approve each search.
- Text that looks like a key or token is refused. Forgetting removes the text from `data/memory.db` only: the audit log (`data/ghost.db`) still holds the arguments of every call, including each proposed preference, approved or not. Both stay on this computer. `GHOST_MEMORY=false` switches it all off. Plan: [docs/plans/phase-7.md](docs/plans/phase-7.md).

## The browser (Phase 2, off by default)

```bash
uv sync
uv run playwright install chromium     # one-time download, several hundred MB, into your user folder
# in .env:  GHOST_BROWSER=true
uv run ghost do "Open https://example.com and tell me what the page is for"
```

- Ghost starts its **own** Chromium (a visible window) with an **empty profile**: no logins, no cookies, nothing from your own browser. The profile is deleted when the task ends. Set `GHOST_BROWSER=false` (the default) and the agent isn't offered any browser tool and Playwright isn't loaded.
- Every `open`, `follow_link`, `fill` and `click` asks you first. The prompt names the **site** first, then the exact address, text or button (a click on a form button also shows where the form sends to and what is typed in it). Approving an open or a link approves that site for the rest of the task; the text of its pages is then sent to the model provider without asking again.
- All traffic goes through Ghost's own filter: only `https` to port 443, only public addresses (never your router, your local network or `localhost`).
- **After a task has read file text, window contents or a screenshot, it can't use the web any more** (so a file can't be sent out). Start a new task.
- Never filled: passwords, payment cards, one-time codes, hidden fields, uploads. No downloads, no pop-ups. Frames from another site and blank frames are not read or used. A click prompt describes the button that really reacts (the nearest button, field or link, through shadow roots) and refuses an element that holds, or sits in, another button, link, field or embedded frame. Names and values in a form are shown whole or the click is refused; nothing is cut silently. A page can still change things during the click itself, after the last check.
- Chromium gets its security updates only with new Playwright versions: update `playwright` and run the install command again regularly. **After every Playwright update run `uv run pytest -m browser`**: Ghost reads Playwright's page-text format and its mail-handler setting (`mailto:` is sent to an address Ghost refuses instead of starting your mail program; tested with Chromium 160 and for `mailto` only), and the browser tests are what notices a change in the page-text format. They can **not** notice a change in the `mailto:` setting (a headless browser has no mail program): after an update repeat the visible `mailto:` check in the acceptance document.
- The manual check is [docs/plans/phase-2-acceptance.md](docs/plans/phase-2-acceptance.md).

## Connected services (Phase 9c)

```bash
uv run ghost connections               # what is connected, and which tools are ticked
uv run ghost connections add learn     # or deepwiki, github, linear, airtable, notion, todoist, atlassian, or https://your.server/path
uv run ghost connections remove github
```

- Notion, Todoist and Atlassian are connected by signing in on the service's own page (Ghost shows both hosts first); Linear takes a key or a sign-in (an empty key on the command line). Tried for real on 2026-12-25: Ghost's own sign-in code against Notion, Todoist and Atlassian up to their login pages (registration and rights accepted), and Linear's metadata. The owner has signed in to Notion and created a page through it; Todoist, Atlassian, renewal and cancelling at a real service are not verified. Disconnecting deletes the tokens here and asks the service to cancel them; so does signing in again, for the old ones. Connecting again keeps your ticks; a new or changed tool starts off.
- A token is typed hidden, never as an argument, and stored sealed with Windows DPAPI. Give it the fewest rights. Tick and untick tools on the page (`ghost ui`, Connections).
- Every call is asked alone, with every value it sends. It may be approved after Ghost read private data: read the question. Plan: [docs/plans/phase-9c.md](docs/plans/phase-9c.md).

## The demo website (D75)

A static copy of Ghost's page that plays recorded runs on made-up data: nothing runs there. Published at [ghost-demo-pi.vercel.app](https://ghost-demo-pi.vercel.app) with three recordings (sorting files, a web report, an email with hidden orders); the Notion one is still to come. Plan: [docs/plans/demo-site.md](docs/plans/demo-site.md).

```bash
uv run --no-sync python tools/demo/record.py 1     # one real run of task 1 to 4; you answer each question
cd ui && npm run build:demo                        # ui/demo-dist/ (not committed)
```

## Development

```bash
uv run pytest                # tests
uv run pytest -m desktop     # opt-in live tests: they drive a Ghost-owned window on your desktop (Windows)
uv run pytest -m browser     # opt-in: a real headless Chromium on pages the tests make themselves (no internet)
uv run pytest -m llm         # opt-in live tests: call the real model API with your key (about ten requests)
uv run ruff check .          # lint
uv run ruff format .         # format
```

## Configuration

All settings come from environment variables or `.env` (see [.env.example](.env.example)). **On Windows, put keys in `.env`, not in Windows environment variables:** code running inside Ghost's sandbox can read your user environment variables (see [docs/REDTEAM.md](docs/REDTEAM.md)). The important ones:

| Variable | Purpose | Default |
|---|---|---|
| `GHOST_LOG_LEVEL` | Log verbosity (logs are JSON lines on stderr) | `INFO` |
| `GROQ_API_KEY` | LLM API key | unset |
| `GHOST_LLM_BASE_URL` | Any OpenAI-compatible endpoint; must be `https` (or `http` on localhost) | Groq |
| `GHOST_DESKTOP_APPS` | JSON list of process names for desktop input and agent reads, e.g. `["notepad"]` | `[]` (none) |
| `GHOST_AGENT_MODEL` / `GHOST_VISION_MODEL` | Model IDs | `openai/gpt-oss-120b` / `qwen/qwen3.8-27b` |
| `GHOST_BROWSER` | `true` offers the agent the browser tools (visible Chromium, empty profile) | `false` |
| `GHOST_ALLOWED_ROOTS` | JSON list of folders the agent may touch | `[]` (none) |
| `GHOST_WEB_SEARCH` | `false` removes the web search tool | `true` |
| `GHOST_TAVILY_API_KEY` | The key for web search (Tavily); empty = no search | unset |
| `GHOST_MEMORY` | `false` turns off preferences and task history (nothing is opened, written or offered) | `true` |

## Documentation

| Doc | What's in it |
|---|---|
| [docs/PROJECT_BRAIN.md](docs/PROJECT_BRAIN.md) | Product vision and current state |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Technical architecture and execution flow |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Architecture decisions and risks |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Phases, progress, upcoming work |
| [docs/LEARNING_GUIDE.md](docs/LEARNING_GUIDE.md) | How everything works, explained for learning and interviews |
