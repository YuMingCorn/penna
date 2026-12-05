import json

import pytest

from penna.context.skill_usage import read_totals
from penna.tools.mcp import MCPHttpClient

SEPARATORS = [" ", " ", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"]


@pytest.mark.parametrize("separator", SEPARATORS)
def test_an_event_stream_message_holding_a_unicode_line_separator_is_still_read(separator):
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"text": f"a{separator}b"}}, ensure_ascii=False)
    client = MCPHttpClient("srv", "http://localhost/mcp")
    result = client._parse_body("text/event-stream", f"data: {payload}\n\n", 1)
    assert result == {"text": f"a{separator}b"}


@pytest.mark.parametrize("separator", SEPARATORS)
def test_a_skill_usage_line_holding_a_unicode_line_separator_is_still_counted(tmp_path, separator):
    name = f"skill{separator}x"
    line = json.dumps({"name": name, "ts": 1.0, "via": "tool"}, ensure_ascii=False)
    path = tmp_path / "usage.jsonl"
    path.write_text(line + "\n", encoding="utf-8", newline="\n")
    assert read_totals(path)[name].count == 1
