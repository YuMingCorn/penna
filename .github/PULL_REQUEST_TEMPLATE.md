## Why

State the problem or goal this pull request solves.

## What changed

- List the concrete changes made.

## Verification

- [ ] Ran `uv run python scripts/verify.py --tier precommit` (or `--tier fast` for local single-module changes).
- [ ] Updated relevant tests covering happy path, edge cases, and error paths.
- [ ] Updated docs or `CHANGELOG.md` if behavior or user-facing contracts changed.
- [ ] Regenerated `CODEBASE_MAP.md` with `uv run python scripts/codemap.py` if modules or public contracts changed.
