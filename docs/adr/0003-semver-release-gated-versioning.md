# Adopt release-gated Semantic Versioning 2.0.0

Status: Implemented (active since 0.2.0)
Date: 2026-12-11

Penna previously bumped `__version__` in `src/penna/__init__.py` and appended an entry to `CHANGELOG.md` on every commit that touched `src/penna/`. A pre-commit hook and `scripts/bump_version.py` enforced that rule. That workflow generated 349 patch numbers in `0.0.x` and 54 in `0.1.x`. Version numbers stopped signaling compatibility, and `CHANGELOG.md` grew into a 1,860-line commit dump. Starting at `0.2.0`, we replaced per-commit bumping with release-gated Semantic Versioning 2.0.0 and Keep a Changelog. We now increment `__version__` only at release cut after `uv run mypy`, `uv run pytest`, and required TLA+ checks pass.

## Considered options

- Keep per-commit auto-bumping through `scripts/bump_version.py` and `.githooks/pre-commit`. We dropped this approach because internal refactors, small fixes, and breaking changes all incremented the same patch digit. Users could not judge upgrade risk from a version number, and `CHANGELOG.md` accumulated per-commit noise.
- Compute release versions automatically from Conventional Commit prefixes in CI. We rejected this approach because commit subjects often omit compatibility effects across settings, hooks, and tool contracts. Maintainers still need to review the bump level and write release notes by hand.

## Consequences

- Daily development commits record user-facing changes under `Unreleased` in `CHANGELOG.md` without editing `src/penna/__init__.py`.
- Every release cut records an explicit `MAJOR`, `MINOR`, or `PATCH` justification in `CHANGELOG.md` and requires green `uv run mypy` and `uv run pytest` runs.
- Releases that modify the tool-turn lifecycle core also require passing TLA+ and TLC model checks before bumping `__version__`.
- Individual pre-0.2.0 commits stay in `git log`, while `CHANGELOG.md` retains milestone digests for `0.0.x` and `0.1.x`.
