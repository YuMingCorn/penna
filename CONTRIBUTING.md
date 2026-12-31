# Contributing to Penna

This guide covers repository workflow, local setup, verification gates, versioning, and releases. For architecture details, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). For test commands and packaging steps, see [docs/development.md](docs/development.md).

## Branching model

- Keep `master` green at all times.
- Create short-lived branches from `master` with one of these prefixes:
  - `feat/` for new features
  - `fix/` for bug fixes
  - `refactor/` for code structure changes with no behavior change
  - `docs/` for documentation-only changes
  - `chore/` for tooling, CI, and maintenance work
- Use [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/) for commit messages, such as `fix(cli): defer SIGINT during asyncio import`.
- Delete each branch after you merge it.

## Local setup

Install dependencies and enable the repository git hooks once per clone.

```bash
uv sync --extra test
git config core.hooksPath .githooks
```

On Windows consoles with a non-UTF-8 locale, set `PYTHONUTF8=1` before running `pytest`.

The `.githooks/pre-commit` hook runs two checks:

1. When you stage `src/penna/__init__.py` and change `__version__`, the hook checks that `__version__` is a valid PEP 440 version and that `CHANGELOG.md` contains a matching `## [<version>]` section.
2. When you stage files under `src/penna/`, `scripts/`, `tests/`, or `pyproject.toml`, the hook runs `uv run python scripts/verify.py --tier precommit`.

`CODEMAP.md` and `docs/codemap/` are local-only generated navigation maps (gitignored, not committed); run `uv run python scripts/codemap.py` to refresh them locally when modules or public contracts change.

## Risk-tiered verification

Run the gate that matches the scope of your change.

| Scope | Command | Checks run |
|---|---|---|
| Local or single-module change | `uv run python scripts/verify.py --tier fast` | Ruff (including `ANN401`), AST guard, codemap check, `mypy --strict` on non-CLI packages and guard scripts. Add `--testmon` for impacted unit tests. |
| Cross-module, public contract, or startup-path change | `uv run python scripts/verify.py --tier precommit` | Tier fast plus `mypy` CLI ratchet, deterministic startup probes, and H1 through H11 checks in `scripts/harness_audit.py`. |
| Pre-merge or release integration | `uv run python scripts/verify.py --tier full` | Tier precommit plus startup timing probes, full audit, and the full offline `pytest` suite. |
| After reducing legacy debt or eager imports | `uv run python scripts/verify.py --tighten` | Refreshes local `CODEMAP.md` and `docs/codemap/`, and lowers ceilings in `scripts/arch_baseline.json`. |

Never raise baseline ceilings in `scripts/arch_baseline.json`. Do not add bare `Any`, `cast()`, `# type: ignore`, or unjustified `# noqa`.

## Versioning policy

Penna uses [Semantic Versioning 2.0.0](https://semver.org/spec/v2.0.0.html) with PEP 440 version strings in `src/penna/__init__.py`.

During `0.x`:

- Increment PATCH (`0.10.x`) for bug fixes, performance fixes, and documentation changes.
- Increment MINOR (`0.x.0`) for new features or breaking changes.
- Format pre-releases in PEP 440 inside `src/penna/__init__.py` (for example `0.11.0b1`), and map them to SemVer git tags (for example `v0.11.0-beta.1`).

Before tagging `1.0.0`, Penna must satisfy three criteria:

1. Public Python SDK exports (`Agent`, `Event`, `OutputSchema`, `PermissionResult`, `query`) have stable signatures and documented compatibility rules.
2. CLI flags, JSON output contracts (`-p --output-format json|stream-json`), and `penna acp` have documented deprecation windows.
3. Configuration schemas (`~/.penna/settings.json`, `.penna/settings.json`, `.penna/settings.local.json`) migrate forward without silent data loss.

## Release cadence & regression discipline

- **Pre-release stabilization**: Before each minor release (for example `v0.16.0`), cut a short `-rc` window (for example `v0.16.0-rc.1` -> `v0.16.0`) under a bugfix-only freeze.
- **48-hour fix-or-revert SLA**: Any regression introduced on `master` must be fixed or reverted within 48 hours.
- **Regression fix trailer**: Commits that fix a regression must include a `Fixes: <12-char-sha> ("<subject>")` trailer referencing the offending commit.
- **Patch releases**: Patch releases (`v0.15.x`) are bugfix-only.
- **Non-core feature freeze**: During core stabilization cycles, keep non-core surfaces (such as Web Studio, SSH Remote, and Plugin Marketplace) in bugfix-only freeze and pause new features there.

## Release checklist

1. Confirm `master` is green in CI and locally with `uv run python scripts/verify.py --tier full`.
2. Move release notes from `## [Unreleased]` to a dated `## [X.Y.Z] - YYYY-MM-DD` section in `CHANGELOG.md`, and update comparison links at the bottom of the file.
3. Update `__version__` in `src/penna/__init__.py` to `X.Y.Z`.
4. Commit both files together on `master` (for example `chore(release): bump version to X.Y.Z`).
5. Push `master`, wait for `.github/workflows/ci.yml` to pass on that exact commit SHA (for an `assets/**`-only commit where push CI does not run, trigger `workflow_dispatch` on `master`), then tag and push the tag:

```bash
git push origin master
# Wait until .github/workflows/ci.yml passes on the pushed master commit SHA.
git tag -a vX.Y.Z -m "Release vX.Y.Z"
git push origin vX.Y.Z
```

Both stable tags and `-rc` tags require `origin/master` ancestry and a passing `ci.yml` run for the tagged commit SHA. Stable tags fail fast without a non-empty matching `CHANGELOG.md` entry.

Pushing a `v*` tag triggers `.github/workflows/release.yml`, which builds the wheel, sdist, and standalone executables and publishes them to [GitHub Releases](https://github.com/YuMingCorn/penna/releases).
