# Three-tier progressive disclosure layout

Organize each skill folder so Penna loads only what the current turn needs:

```text
<skill-name>/
  SKILL.md          # <= 500 lines: trigger scope, workflow checklist, hard rules, pointers to references/
  references/       # Detailed rubrics, checklists, API notes, examples (read on demand with Read)
  scripts/          # Deterministic helper scripts invoked via Bash
  assets/           # Templates or static data files
```

## Size budgets enforced by Penna

- Catalog budget (`<available-skills>`): scales at 2% of the model context window (clamped between 1,000 and 16,000 chars). Keep `description` crisp so all skills fit.
- Body target: <= 500 lines. Penna injects an authoring warning above 500 lines.
- Hard truncation ceiling: 800 lines or 32,000 characters. Penna truncates `SKILL.md` beyond this ceiling so oversized skills cannot flood the context window.
