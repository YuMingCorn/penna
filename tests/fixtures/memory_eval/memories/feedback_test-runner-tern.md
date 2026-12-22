---
name: How to run tests in tern
description: Test command for the tern repo is uv run pytest -q -x, with the slow marker skipped by default
type: feedback
---
In the tern repo, run tests with `uv run pytest -q -x`.
Tests marked `slow` call a real model and are deselected by default; run them only when asked, with `-m slow`.
**Why:** Wei-Ting wants fast feedback, and the slow suite needs a live model and takes about 20 minutes.
**How to apply:** use this exact command in tern; never bare `pytest` or `python -m pytest` outside uv.
