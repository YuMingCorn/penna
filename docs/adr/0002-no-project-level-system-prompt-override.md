# Keep /init scoped to AGENTS.md, forbid project SYSTEM.md overrides, and allow user system-append

Status: Implemented (2026-12-11 baseline; 2026-12-15 amendment Proposed; extended by ADR 0006)
Date: 2026-12-11 (amended 2026-12-15)

We evaluated having `/init` generate both `SYSTEM.md` and `AGENTS.md` in project repositories for per-project system prompt customization. We decided to keep `/init` scoped to `AGENTS.md` and keep core system prompt rules in code, forbidding project-level `SYSTEM.md` override files so untrusted repositories cannot rewrite tool or permission boundaries.

In the 2026-12-15 amendment, we upgrade Penna's built-in static `BASE` prompt in `src/penna/context/prompt.py` to a modular 3-4K-token engineering and data-analysis contract (with an automatic lean fallback for small context windows `<= 32K`), move the changing calendar date (`Today`) out of the static system prompt prefix to preserve cross-day KV-cache reuse, and allow an explicit user-scope `~/.penna/system-append.md` file for personal instructions while keeping project-level overrides forbidden.

## Considered options

- Generate a project-level `SYSTEM.md` that replaces or overrides the built-in system prompt. We rejected this because untrusted repositories could rewrite tool and permission rules, copied prompts drift from tool schemas and `ToolSearch` metadata, and per-project overrides break local KV-cache prefix reuse.
- Keep user-level `~/.penna/system-append.md` forbidden forever. We originally dropped it in 2026-12-11 for lack of a concrete use case, and reversed this in 2026-12-15 so local-model operators can tune personal workflow defaults without forking Penna's source code.
- Keep the 11-line minimal `BASE` prompt for all context windows. We replaced it with a modular 3-4K-token default (plus a `<= 32K` lean variant) because 128K-256K local models need explicit read-before-edit, verification, data-analysis sanity check, and stuck-escalation discipline to handle real engineering tasks reliably.

## Consequences

- Project instructions, workflows, and conventions stay in `AGENTS.md`, which supports `@import`.
- Core system prompt rules stay versioned alongside tool schemas and permission logic in `src/penna/context/prompt.py`.
- Optional user-scope `~/.penna/system-append.md` is appended as a bounded static user block after built-in base rules; project or local directories can never override or append to the core system prompt.
- Dynamic date context (`Today`) is injected outside the frozen static prefix so multi-day sessions retain local KV-cache prefix hits.
