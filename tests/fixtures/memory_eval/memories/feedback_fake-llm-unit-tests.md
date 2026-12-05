---
name: Unit tests use FakeLLM
description: In unit tests, replace the model client with the FakeLLM stub instead of calling an endpoint
type: feedback
---
Unit tests under `tests/unit/` get the scripted `FakeLLM` stub through the `fake_llm` fixture (`tests/fakes.py`).
A unit test never calls a real endpoint.
**Why:** unit tests run on every save and in CI, where there is no GPU.
**How to apply:** for any new unit test that touches the model client, take the `fake_llm` fixture and script the replies it needs.
