# Ghost

A personal AI computer-use agent: you give it an instruction in plain language, and it performs the task on your computer (files, browser, desktop apps). It verifies the result and asks before anything risky.

> **Status: Phase 0 (Foundation).** Ghost can describe its platform and configuration; it cannot act on your computer yet. See [docs/ROADMAP.md](docs/ROADMAP.md).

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
