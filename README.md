<p align="center"><img src="assets/penna-icon.svg" width="128" alt="penna quill icon"></p>
<h1 align="center">penna</h1>
<p align="center">A local-first terminal agent harness for OpenAI-compatible, Anthropic, Gemini, and OpenAI Codex models.</p>
<p align="center">
  <a href="docs/quick-start.md">Quick Start</a> ·
  <a href="docs/python-sdk.md">Python SDK</a> ·
  <a href="docs/ARCHITECTURE.md">Architecture</a> ·
  <a href="README.zh-TW.md">繁體中文</a>
</p>

## Overview

**penna** connects your local terminal (or Python code) to self-hosted OpenAI-compatible servers—such as vLLM, SGLang, Ollama, llama.cpp, and LM Studio—as well as native Anthropic, Gemini, and OpenAI Codex APIs. It reads and edits code, runs shell commands, inspects images and documents (PDF, DOCX, XLSX, PPTX), isolates parallel work in git worktrees, and records lossless opt-in execution traces.

> **Single-user design:** Run penna locally on your own machine against your own model endpoints. Do not deploy penna as a shared multi-user service.

## Key features

- **Local & cloud model routing** — Empty-by-default model pool with `/model` setup, live health & slot probing, and role-based routing (`lead`, `subagent`, `classifier`, `compact`) across quality/overflow tiers.
- **Deterministic safety & recovery** — Six permission modes (`default`, `acceptEdits`, `plan`, `auto`, `dontAsk`, `bypassPermissions`), workspace trust gating, git-tree checkpoints with `/rewind`, and crash-safe session WAL replay.
- **Context engineering** — Frozen system prefixes for KV-cache stability, multi-layer compaction with `<context-pointer>` recovery, on-demand deferred tools (`ToolSearch`), and scoped cross-session memory.
- **Subagents & extensibility** — Foreground and background subagents with git worktree isolation, lifecycle hooks, MCP client support, declarative plugin packs, and skills.
- **Opt-in lossless tracing** — Content-addressed execution traces (`--trace`) with one-command export to OpenAI SFT JSONL and Harbor ATIF v2.0 NDJSON (secrets redacted by default).
- **TUI, Unix pipes & Python SDK** — Full-screen terminal UI, single-shot `-p` JSON/stream-json mode for CI, and an embeddable async `query()` Python API.

## Quick start

### One-line install (prebuilt executable, no Python required)

```bash
# Linux (x64) / macOS (Apple Silicon)
curl -fsSL https://raw.githubusercontent.com/YuMingCorn/penna/master/install.sh | sh
```

```powershell
# Windows (PowerShell)
irm https://raw.githubusercontent.com/YuMingCorn/penna/master/install.ps1 | iex
```

Or install from source with **Python 3.11+**:

```bash
uv tool install git+https://github.com/YuMingCorn/penna.git
```

Or download directly from [GitHub Releases](https://github.com/YuMingCorn/penna/releases/latest).

### Launch

```bash
cd your-project
penna
```

Run `/model` inside penna to add your first model node, or launch directly with flags:

```bash
penna --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
```

See [docs/quick-start.md](docs/quick-start.md) for CLI flags, permission modes, and tracing setup, or [docs/python-sdk.md](docs/python-sdk.md) to embed penna in Python.

## Documentation

| Guide | What it covers |
|---|---|
| [Quick Start](docs/quick-start.md) | Installation, model setup, CLI flags, subcommands, permission modes, and tracing. |
| [Python SDK](docs/python-sdk.md) | Embedding `Agent`, `query()`, typed `Event` streams, permission callbacks, and optional modules. |
| [Architecture](docs/ARCHITECTURE.md) | Package boundaries, turn lifecycle, invariants, and verification pyramid. |
| [Development & Testing](docs/development.md) | Running unit/E2E/PTY tests, `mypy`, TLA+ verification, live benchmarks, and packaging. |
| [Glossary](GLOSSARY.md) | Domain terminology used across code and docs. |

## License

MIT
