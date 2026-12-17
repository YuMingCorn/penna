# Keep /init scoped to AGENTS.md, forbid project SYSTEM.md overrides, and allow user system-append

Status: Implemented (2026-12-11 baseline, 2026-12-15 amendment, and 2026-12-17 local-model cache-safe amendment; extended by ADR 0006)
Date: 2026-12-11 (amended 2026-12-15, 2026-12-17)

We evaluated having `/init` generate both `SYSTEM.md` and `AGENTS.md` in project repositories for per-project system prompt customization. We decided to keep `/init` scoped to `AGENTS.md` and keep core system prompt rules in code, forbidding project-level `SYSTEM.md` override files so untrusted repositories cannot rewrite tool or permission boundaries.

In the 2026-12-15 amendment, we upgraded Penna's built-in static `BASE` prompt in `src/penna/context/prompt.py` to a modular engineering and data-analysis contract (with an automatic `BASE_LEAN` fallback for small context windows `<= 32K` and read-only `Explore` **Subagents**), and allowed an explicit user-scope `~/.penna/system-append.md` file for personal instructions while keeping project-level overrides forbidden.

In the 2026-12-17 amendment, we tightened the **Frozen System Prefix** specifically for local quantized and MoE coding models:
- Trimmed `BASE` to a crisp ~1.1K–1.6K-token five-section XML contract (`<role>`, `<workflow>`, `<reasoning_discipline>`, `<tool_and_context_hygiene>`, `<hard_rules>`) with explicit anti-overthinking, two-strike anti-loop circuit breaking, and bounded-read/output-filtering hygiene, and aligned `BASE_LEAN` to the same XML structure.
- Moved volatile runtime state (`Current date` and `Permission mode`, including **Plan Mode** and `auto` guidance) completely out of the `role: "system"` message into an append-only late-bound **System Reminder** (`<system-reminder>`) injected on the first turn and only when date or mode changes, eliminating cross-day and `/mode`-switch KV-cache invalidation.
- Enforced strictly deterministic ordering across `<available-skills>` (removing usage-frequency drift and capping descriptions to compact one-line triggers under a tighter 6,000-char ceiling), `<deferred-tools>` (frozen across `ToolSearch` activations), and active tool schemas, and trimmed `<memory>` boilerplate instructions while preserving all memory safety and indexing contracts.

## Considered options

- Generate a project-level `SYSTEM.md` that replaces or overrides the built-in system prompt. We rejected this because untrusted repositories could rewrite tool and permission rules, copied prompts drift from tool schemas and `ToolSearch` metadata, and per-project overrides break local KV-cache prefix reuse.
- Keep user-level `~/.penna/system-append.md` forbidden forever. We originally dropped it in 2026-12-11 for lack of a concrete use case, and reversed this in 2026-12-15 so local-model operators can tune personal workflow defaults without forking Penna's source code.
- Keep `Current date` and `Permission mode` inside the tail of `role: "system"` (the 2026-12-15 layout). We superseded this in 2026-12-17 because single-slot local servers match prefixes across the entire message list: mutating even the tail of the system message on midnight rollover or `/mode` toggle evicted the entire conversation's KV cache.
- Keep the 2026-12-15 3–4K-token `BASE` prose plus 1.1K-token `<memory>` boilerplate and 16K-char skill descriptions. We compressed them in 2026-12-17 because quantized 30B–35B MoE models suffer attention dilution, overthinking, and context bloat when static scaffolding consumes 6K–10K tokens before turn 1.

## Consequences

- Project instructions, workflows, and conventions stay in `AGENTS.md`, which supports `@import`.
- Core system prompt rules stay versioned alongside tool schemas and permission logic in `src/penna/context/prompt.py`.
- Optional user-scope `~/.penna/system-append.md` is appended as a bounded static user block after built-in base rules; project or local directories can never override or append to the core system prompt.
- The **Frozen System Prefix** (`role: "system"`) contains zero per-turn volatile fields; `Current date` and `Permission mode` arrive in a late-bound **System Reminder** (`<system-reminder>`) on turn 0 and whenever date or mode changes, keeping local KV-cache prefix hits intact across turns, days, and `/mode` switches.
