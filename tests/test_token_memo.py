from __future__ import annotations

from penna.cli.views import context_estimate
from penna.context.compact import MessageTokenMemo, estimate_tokens
from penna.context.session import Session
from penna.runtime.loop import _Tokens

from .agent_factory import make_agent
from .fake import FakeModel


def conversation(turns: int) -> list[dict]:
    messages: list[dict] = [{"role": "user", "content": "請幫我看 runtime"}]
    for i in range(turns):
        messages.append({"role": "assistant", "content": f"看 {i}", "_thinking": "想" * 40,
                         "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "Read", "arguments": "{}"}}]})
        messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"result {i} " * 50})
    return messages


def test_the_memo_total_equals_the_plain_estimate_as_the_conversation_grows():
    messages, memo = conversation(12), MessageTokenMemo()
    for end in range(1, len(messages) + 1):
        assert memo.total(messages[:end]) == estimate_tokens(messages[:end])


def test_a_tail_total_counts_only_the_messages_from_start():
    messages, memo = conversation(6), MessageTokenMemo()
    memo.total(messages)
    assert memo.total(messages, 5) == estimate_tokens(messages[5:])


def test_a_message_whose_content_was_replaced_in_place_is_estimated_again():
    messages, memo = conversation(4), MessageTokenMemo()
    memo.total(messages)
    messages[2]["content"] = "[cleared]"
    assert memo.total(messages) == estimate_tokens(messages)


def test_a_message_that_gained_a_key_in_place_is_estimated_again():
    messages, memo = conversation(4), MessageTokenMemo()
    memo.total(messages)
    messages[1]["name"] = "x" * 200
    assert memo.total(messages) == estimate_tokens(messages)


def test_the_model_view_ignores_private_keys_like_the_messages_sent_to_the_model(tmp_path):
    session = Session.create(tmp_path, persist=False)
    session.messages.extend(conversation(5))
    assert MessageTokenMemo(model_view=True).total(session.messages) == estimate_tokens(session.model_messages())
    assert MessageTokenMemo().total(session.messages) > estimate_tokens(session.model_messages())


def test_tokens_current_matches_the_plain_estimate_with_and_without_a_reported_prompt():
    messages, system = conversation(8), "system text " * 100
    tokens = _Tokens()
    plain = estimate_tokens([{"role": "system", "content": system}, *messages])
    assert tokens.current(system, messages) == plain
    tokens.report(10_000_000, 6)
    added = estimate_tokens(messages[6:])
    assert tokens.current(system, messages) == max(plain, 10_000_000 + added)
    tokens.reset()
    assert tokens.current(system, messages) == plain


def test_a_changed_system_prompt_is_estimated_again():
    messages, tokens = conversation(3), _Tokens()
    first = tokens.current("a" * 40, messages)
    assert tokens.current("a" * 4000, messages) > first
    assert tokens.current("a" * 40, messages) == first


def test_the_status_line_estimate_equals_the_plain_estimate_as_messages_arrive(tmp_path):
    agent = make_agent(tmp_path, FakeModel())
    session = agent.scope.session
    for message in conversation(6):
        session.append(message)
        plain = estimate_tokens([{"role": "system", "content": agent.system_prompt()}, *session.model_messages()])
        assert context_estimate(agent) == plain
