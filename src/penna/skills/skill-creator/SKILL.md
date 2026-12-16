---
name: skill-creator
description: Create, trim, and trigger-eval Penna skills with three-tier progressive disclosure.
---

# Skill creator

Use this meta-skill when authoring a new Penna skill, shrinking an oversized `SKILL.md`, or improving whether models trigger an existing skill on the right prompts.

## Three-tier progressive disclosure

Keep every skill small at load time so context does not rot:

1. Tier 1 (always in `<available-skills>`): YAML frontmatter `name` and `description`. Write the `description` to state exact trigger conditions and exclusions in 1 to 2 sentences.
2. Tier 2 (loaded on demand by `Skill` or `/<name>`): `SKILL.md` body. Stay under 500 lines (Penna warns above 500 lines and truncates at 800 lines or 32,000 chars).
3. Tier 3 (read selectively via `Read` or run via `Bash`): sibling `references/`, `scripts/`, and `assets/` folders in the skill directory.

Read `references/progressive-disclosure.md` before restructuring a large skill.

## Iterative authoring workflow

Follow these four steps in order:

1. Draft the skill package in `.penna/skills/<name>/` (project scope) or `~/.penna/skills/<name>/` (personal scope) with concise `SKILL.md` plus sibling `references/`, `scripts/`, or `assets/` files.
2. Build a class-balanced trigger evaluation set: at least 6 positive prompts that MUST trigger the skill and 6 hard-negative prompts that look related but MUST NOT trigger it. Read `references/eval-protocol.md` for the exact format.
3. Run each prompt with fresh context using either `Agent` subagents (`permission_mode="plan"`) or headless `penna -p "<prompt>" --output-format stream-json` commands. Record whether the first tool decision invokes `Skill(name="<name>")`.
4. Inspect traces for false negatives (missed triggers) and false positives (spurious triggers). Tighten the frontmatter `description` and move bulky procedures into `references/`, then rerun the eval set until both precision and recall meet your bar.

## Hard rules

- Always create new Penna skills in `.penna/skills/<name>/SKILL.md` (project) or `~/.penna/skills/<name>/SKILL.md` (personal), never under `.claude/` unless the user explicitly requests Claude Code compatibility.
- Never create a new built-in tool or runtime plugin when a skill plus standard scripts suffices.
- Never place secrets or hardcoded machine paths inside a project skill.
- Verify the final `SKILL.md` line count is at or below 500 lines before finishing.
