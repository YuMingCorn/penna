"""Summary compaction without the main-prefix request (the cold path): what the summarizer is told, how the header
joins a multimodal first kept message, and when no request goes out at all."""

from __future__ import annotations

from pathlib import Path

import pytest

from penna.context.compact import CompactionConfig, SUMMARY_PROMPT
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.compaction import compact_now

from .agent_factory import make_agent
from .fake import FakeModel, text


def _agent(tmp_path: Path, model: FakeModel, **cfg):
    ctx = make_agent(tmp_path, model, compaction=CompactionConfig(**cfg), session=Session.create(tmp_path, persist=False))
    return ctx, ctx.scope.session


def _old_turns(session: Session, n: int = 3) -> None:
    for i in range(n):
        session.append({"role": "user", "content": f"old question {i} " + "x" * 600})
        session.append({"role": "assistant", "content": f"old answer {i} " + "y" * 600})


async def _run(agent, extra: str = "") -> list[ev.Event]:
    return [e async for e in compact_now(agent, extra)]


@pytest.mark.asyncio
async def test_cold_summary_request_names_the_messages_kept_after_it(tmp_path):
    model = FakeModel(text("SUMMARY"))   # no window fact: the summary request is the cold one
    agent, s = _agent(tmp_path, model, keep_recent_turns=1)
    _old_turns(s)
    s.append({"role": "user", "content": "fix the bug in stock.py"})
    s.append({"role": "assistant", "content": "I edited stock.py"})
    await _run(agent, "keep every path")
    (request,) = model.requests
    last = request[-1]["content"]
    assert last.startswith(SUMMARY_PROMPT.split("\n")[0])
    assert "The newest 2 messages stay in the conversation word for word after your summary" in last
    assert "fix the bug in stock.py" in last   # the note quotes the first kept message so the model finds the start
    assert "keep every path" in last
    assert "call no tool" not in last   # this request lists no tools


@pytest.mark.asyncio
async def test_summary_keeps_an_image_message_as_blocks_with_the_header_in_front(tmp_path):
    model = FakeModel(text("SUMMARY"))
    agent, s = _agent(tmp_path, model, keep_recent_turns=1)
    _old_turns(s)
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    s.append({"role": "user", "content": [{"type": "text", "text": "look at this picture"}, image]})
    s.append({"role": "assistant", "content": "I see it"})
    await _run(agent)
    first = s.messages[0]
    assert isinstance(first["content"], list)
    assert first["content"][0]["type"] == "text" and "SUMMARY" in first["content"][0]["text"]
    assert first["content"][1:] == [{"type": "text", "text": "look at this picture"}, image]


@pytest.mark.asyncio
async def test_no_summary_request_when_even_an_empty_summary_cannot_shorten_the_conversation(tmp_path):
    model = FakeModel(text("SUMMARY"))
    agent, s = _agent(tmp_path, model, keep_recent_turns=5)   # the kept tail covers the whole conversation
    s.append({"role": "user", "content": "hello"})
    s.append({"role": "assistant", "content": "hi"})
    before = list(s.messages)
    events = await _run(agent)
    assert model.requests == []
    done = [e for e in events if isinstance(e, ev.CompactionDone)]
    assert len(done) == 1 and done[0].tokens_after == done[0].tokens_before
    assert "不會讓對話變短" in done[0].detail
    assert s.messages == before
