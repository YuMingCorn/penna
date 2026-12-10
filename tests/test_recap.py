"""/recap 的確定性事實：「改了哪些檔」依工具登錄表裡 kind == "edit" 的工具，不依一份手寫的名稱清單。"""

from __future__ import annotations

import json
from typing import Any

from penna.context.recap import gather
from penna.tools import default_tools


def _call(name: str, **args: Any) -> dict[str, Any]:
    return {"role": "assistant", "content": "",
            "tool_calls": [{"id": "c1", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)}}]}


def test_edit_names_come_from_tool_specs_including_office_tools():
    names = default_tools().edit_names()
    assert {"Write", "Edit", "WriteDocument", "WriteSpreadsheet", "UpdateSpreadsheet"} <= names
    assert "Read" not in names and "Bash" not in names


def test_recap_lists_files_changed_by_office_and_plain_edit_tools():
    messages = [
        {"role": "user", "content": "做報告"},
        _call("WriteDocument", file_path="report.docx"),
        _call("UpdateSpreadsheet", file_path="sheet.xlsx", source="old.xlsx"),
        _call("WriteSpreadsheet", file_path="new.xlsx"),
        _call("Edit", file_path="a.py"),
        _call("Read", file_path="not_changed.py"),
    ]
    facts = gather(messages, edit_tools=default_tools().edit_names())
    assert facts.files == ("report.docx", "sheet.xlsx", "new.xlsx", "a.py")
