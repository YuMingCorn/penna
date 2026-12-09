"""Helpers moved out of tests/test_model_add_flow.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations


class ScriptedLayer:
    """依序回答 ask_choice / ask_text；答案是 EOFError 時當成按了 Esc。"""
    is_interactive_tty = True

    def __init__(self, answers: list) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []

    async def _next(self, prompt: str, default: str) -> str:
        self.prompts.append(prompt)
        answer = self.answers.pop(0)
        if answer is EOFError:
            raise EOFError
        return default if answer is None else answer

    async def ask_choice(self, prompt, choices, *, default=None, **_):
        return await self._next(prompt, default or "")

    async def ask_text(self, prompt, *, default=""):
        return await self._next(prompt, default)
