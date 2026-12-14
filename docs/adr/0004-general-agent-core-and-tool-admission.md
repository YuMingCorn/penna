# Adopt a single general agent core and evidence-based tool admission

Status: Implemented (worktree unification delegated to ADR 0008; built-in workflow-scoped subagents governed by ADR 0011)
Date: 2026-12-11

Penna standardizes on a single general-purpose local terminal agent core and governs built-in tools by evidence and boundary clarity rather than domain-specific profiles or a fixed numeric cap. A capability enters the default active tool set only when trace evidence shows models repeatedly fail or mis-select generic tools on it, or when it enforces a deterministic safety or accuracy boundary that shell commands cannot guarantee. Everything else stays in shell commands, external skills, MCP servers, or deferred tools discovered through `ToolSearch`.

## Considered options

- Enforce a hard numeric ceiling such as 15 to 20 active tools. We rejected a fixed quota because arbitrary numbers encourage awkward tool bundling instead of sharp boundaries; trace-backed admission and continuous subtraction counter action-space explosion directly.
- Split the system prompt and tool registry into domain-specific profiles (such as separate profiles for coding, paper reading, research, or document workflows). We rejected domain profiles because each profile fragments system prompts, tool visibility, and testing across workflows that share the same core primitives.
- Collapse unrelated tools into one generic dispatch meta-tool, or let models author and register new runtime tools dynamically. We rejected generic dispatch wrappers because untyped routing weakens JSON Schema validation and permission granularity, and we rejected runtime tool creation because model-generated primitives bypass static permission auditing and cause tool sprawl. Reusable automation belongs in normal scripts run via `Bash`, skills with bundled scripts, or trust-gated MCP servers.

## Consequences

- `model_profile` (`local` vs `frontier`) stays untouched because it tunes model-runtime safeguards rather than user domain personas; domain-specific profiles and profile-gated tool sets are removed. Single-core generalism applies to the lead agent; built-in workflow-scoped subagent roles (`General`, `Explore`, `Plan`, `Worker`) stay encapsulated inside the existing `Agent` tool without adding top-level tools (ADR 0011).
- Specialized binary or document format generation belongs in scripts executed via `Bash`, external skills, or MCP servers rather than built-in deferred tools. General read-only file inspection (including common document formats such as PDF, DOCX, XLSX, and PPTX) stays inside `Read`.
- `ToolSearch` remains Penna's discovery meta-tool, and deterministic caps bound the `<deferred-tools>` catalog and per-session tool activations to curb schema growth and KV-cache invalidation.
- Known tool overlaps are targeted for subtraction or convergence: hiding `Browser` when Playwright is unavailable, unifying task and agent worktrees (detailed in ADR 0008), folding `DeleteMemory` into `Write(delete=true)`, and deferring `BashOutput` while keeping `Monitor` active based on dogfooding trace counts. Narrow action-grouped consolidation remains acceptable for tightly coupled siblings such as the four `Task*` tools.
