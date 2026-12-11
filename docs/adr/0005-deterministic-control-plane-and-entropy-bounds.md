# Enforce a deterministic control plane and context-entropy bounds

Status: Implemented
Date: 2026-12-11

Language models are stateless, probabilistic reasoning engines that drift as context grows, so Penna assigns state durability, KV-cache prefix stability, loop circuit breakers, permission enforcement, completion verification, and context budgets to deterministic system code rather than model compliance. We decided to keep every hard safety boundary purely deterministic, gate probabilistic LLM judges (`auto` mode `PermissionClassifier` and `prompt` hooks) behind a user-scope-only opt-in switch in `~/.penna/settings.json` that defaults to off and fails closed, tighten `plan` mode into a zero-side-effect read-only boundary, and enforce deterministic size and workspace-trust bounds on skills paired with a Claude-style `skill-creator` meta-skill built on three-tier progressive disclosure.

## Considered options

- Remove `auto` mode's `PermissionClassifier` and `prompt` hooks completely. We rejected immediate removal to preserve opt-in Claude Code compatibility for users who explicitly want assistant-judged convenience, provided those layers can never weaken deterministic hard rules and stay off by default.
- Allow project-level `.penna/settings.json` to enable LLM judges, or keep allowing untrusted repositories to run `prompt` hooks and load project skills. We rejected this because untrusted projects could steer control-plane judgment or inject unbounded instructions before workspace trust is granted.
- Build skill creation and auditing as a built-in tool, or hard-reject oversized skills without progressive-disclosure guidance. We rejected a built-in tool because a skill-layer meta-skill edits plain markdown instructions without adding runtime permissions or tool schemas, and we chose warning plus hard truncation to steer authors toward splitting detail into sibling reference files.

## Consequences

- User-scope settings (`~/.penna/settings.json`) control whether LLM-assisted permission classification and `prompt` hooks may run; project settings may only disable or tighten them, never enable them.
- Follow-up implementation must place project-level `prompt` hooks and project-level skills under the workspace trust gate, fixing the current bypass in `settings.py` and `project.py`.
- `plan` mode must be tightened so `auto_allow` does not bypass read-only checks for side-effecting calls (`TaskCreate`, `TaskUpdate`, `KillShell`, and `Browser` navigation); only zero-side-effect read-only tools, `AskUser`, `ToolSearch`, and `plan`-locked subagents may run.
- Mandatory completion verification binds to deterministic `on_stop` `command` hooks configured per project or user rather than hardcoded test commands in core runtime code.
- Follow-up implementation must enforce deterministic budgets on `<available-skills>` in the system prompt (scaling with context window, modeled on Claude Code's 2% catalog budget) and on single `SKILL.md` loads (warning beyond the ~500-line authoring target and truncating at a hard ceiling so details move into sibling `references/`, `scripts/`, and `assets/` folders under three-tier progressive disclosure).
- Follow-up implementation will provide a Claude-style `skill-creator` meta-skill as a standard skill package (no new built-in tool) that guides an iterative workflow: draft concise `SKILL.md` plus supporting folders, run class-balanced positive and negative trigger evals via Penna's existing subagents or `-p` runs, inspect traces to refine instructions, and tune frontmatter `description` text for trigger accuracy.
- Penna records explicitly that `bash_policy.py` provides deterministic lexical inspection rather than an OS-level sandbox, and that LLM-assisted layers (`PermissionClassifier`, `prompt` hooks, and compaction summaries) carry no security-isolation guarantee.
