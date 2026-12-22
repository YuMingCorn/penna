---
name: Integration tests replay recorded responses
description: In integration tests, do not mock the model client; replay recorded model responses instead
type: feedback
---
Integration tests under `tests/integration/` replay real Qwen responses recorded with vcrpy, stored in `tests/cassettes/`.
Do not mock or stub the LLM client there.
**Why:** in November a stubbed client hid a tool-call parsing bug that real Qwen output triggered.
**How to apply:** if a cassette is missing, record it once with `uv run pytest --record-mode=once <test file>` (the test config already targets the desktop endpoint), then commit the YAML file.
