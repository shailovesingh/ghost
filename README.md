# Ghost

A personal AI computer-use agent: you give it an instruction in plain language, and it performs the task on your computer (files, browser, desktop apps). It verifies the result and asks before anything risky.

> **Status: Phase 1a (secured file tools).** Ghost can list, find, read, create folders and move files inside the folders you allow, through one executor that validates, asks, verifies and audits. No LLM, desktop or browser yet. See [docs/ROADMAP.md](docs/ROADMAP.md).

- **Windows 11 first**, Ubuntu GNOME (Wayland) second.
- Security by design: the LLM is treated as an untrusted caller. Every action goes through one deterministic executor: validate → policy → approve → run → verify → audit.

## Setup

Requires [uv](https://docs.astral.sh/uv/). It installs Python 3.12 automatically.

```bash
git clone <repo> ghost && cd ghost
uv sync                      # creates .venv and installs dependencies
cp .env.example .env         # optional for now; the API key is needed from Phase 3
uv run ghost info            # platform + configuration diagnostics
uv run ghost info --json     # same, machine-readable
```

## Using the tools (Phase 1a)

Nothing outside `GHOST_ALLOWED_ROOTS` can be touched, and that list is empty by default. Set it first, for example `GHOST_ALLOWED_ROOTS=["C:/Users/you/Downloads"]` in `.env`.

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

## Development

```bash
uv run pytest                # tests
uv run ruff check .          # lint
uv run ruff format .         # format
```

## Configuration

All settings come from environment variables or `.env` (see [.env.example](.env.example)). The important ones:

| Variable | Purpose | Default |
|---|---|---|
| `GHOST_LOG_LEVEL` | Log verbosity (logs are JSON lines on stderr) | `INFO` |
| `GROQ_API_KEY` | LLM API key (Phase 3+) | unset |
| `GHOST_LLM_BASE_URL` | Any OpenAI-compatible endpoint | Groq |
| `GHOST_AGENT_MODEL` / `GHOST_VISION_MODEL` | Model IDs | `openai/gpt-oss-120b` / `qwen/qwen3.8-27b` |
| `GHOST_ALLOWED_ROOTS` | JSON list of folders the agent may touch | `[]` (none) |

## Documentation

| Doc | What's in it |
|---|---|
| [docs/PROJECT_BRAIN.md](docs/PROJECT_BRAIN.md) | Product vision and current state |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Technical architecture and execution flow |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Architecture decisions and risks |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Phases, progress, upcoming work |
| [docs/LEARNING_GUIDE.md](docs/LEARNING_GUIDE.md) | How everything works, explained for learning and interviews |
