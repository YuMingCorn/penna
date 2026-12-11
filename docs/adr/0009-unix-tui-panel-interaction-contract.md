# Enforce a unified Unix TUI panel interaction contract

Status: Implemented (extends ADR 0006)
Date: 2026-12-11

Penna's interactive TUI panels evolved independently across `/model`, `/model add`, `/config`, `/jobs`, and the transcript pager, creating conflicting mental models where Left/Right arrows mutated model routes directly while `/config` required Enter to enter a picker, `ModelAddPanel` duplicated `NodeForm` without `q` close support, and destructive keys ran without uniform confirmation. Extending ADR 0006's terminal-first principle, we decided to standardize all interactive panels on one Unix-inspired modal interaction contract: two-step Enter editing for both text and choice rows, non-destructive navigation with `j`/`k` and `g`/`G`, strict single-level step-back on `Esc`/`q`, inline `y`/`n` confirmation for every destructive action (where Enter never confirms destruction), and retiring the separate `ModelAddPanel` so `/model add` reuses `NodeForm` directly.

## Considered options

- Keep immediate Left/Right value cycling on choice rows in `/model` while using Enter-to-edit only on text fields. We rejected split rules because accidental arrow presses silently mutated role routes and provider fields, and users had to remember different interaction contracts between `/model` and `/config`.
- Apply two-step Enter and `j`/`k` navigation to inline chat prompts such as permission selectors and `AskUser` (`QuestionForm`) as well. We rejected applying panel rules to inline chat prompts because chat prompts optimize for single-key digit selection and immediate free-text typing.
- Unify `/config` and `/model` onto the same save model (either all draft + `Ctrl+S` or all instant-save on Enter). We rejected forcing one save model because `/model` edits coupled node and role-route graphs that require atomic draft submission, whereas `/config` and `Constants` hold independent single-key settings where instant save on Enter is simpler and expected.

## Consequences

- Every editable text and choice row across `/model`, `NodeForm`, `/config`, and `Constants` requires Enter to enter edit or picker mode, arrows or `h`/`l` (or typing) to modify inside that mode, a second Enter to confirm and exit, and `Esc` to cancel and restore. `context_tokens` selecting `custom` transitions directly from the picker into numeric text editing, and `/config` boolean toggles flip directly on Enter or Space.
- Non-editing navigation across all panels (`ModelManagerPanel`, `NodeForm`, `SettingsPanel`, `JobsPanel`, `PagerPanel`) supports `j`/`k` and `g`/`G` alongside arrow keys, `Tab`/`Shift+Tab` switches tabs, sections, or focus areas, and `Esc`/`q` steps back one level at a time instead of discarding nested state.
- `NodeForm` keeps the user in edit mode when Enter fails validation and prompts `y`/`n` before discarding dirty form edits on `Esc`/`q`. All destructive actions (node deletion, job kill, running subagent stop, constant reset) require explicit `y` confirmation where Enter cancels.
- `ModelAddPanel` and `ModelEntry` are deleted in the same wave as migrating `/model add` onto `NodeForm`, leaving one model-editing form implementation.
