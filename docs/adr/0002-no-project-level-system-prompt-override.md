# Keep /init scoped to AGENTS.md and forbid project-level SYSTEM.md overrides

Status: Implemented (extended by ADR 0006)
Date: 2026-12-11

We evaluated having `/init` generate both `SYSTEM.md` and `AGENTS.md` in project repositories for per-project system prompt customization. We decided to keep `/init` scoped to `AGENTS.md` and keep core system prompt rules in code. Penna does not load user-level or project-level system prompt override files.

## Considered options

- Generate a project-level `SYSTEM.md` that replaces or overrides the built-in system prompt. We rejected this because untrusted repositories could rewrite tool and permission rules. Copied prompts also drift from updated tool schemas and `ToolSearch` metadata, and per-project overrides break local KV cache prefix reuse.
- Add a user-level `~/.penna/system-append.md` file. We dropped this option because no concrete customization use case requires it yet.

## Consequences

- Project instructions, workflows, and conventions stay in `AGENTS.md`, which supports `@import`.
- Core system prompt rules stay versioned alongside tool schemas and permission logic in code.
