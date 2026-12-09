"""Helpers moved out of tests/test_ask_user.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations


YEAR = {"header": "年度", "question": "報表要用哪一年的資料？",
        "options": [{"label": "2023 年", "description": "去年的完整資料"},
                    {"label": "2024 年", "description": "今年到目前為止"}]}
FORMAT = {"header": "格式", "question": "要輸出哪些格式？", "multi_select": True,
          "options": [{"label": "Excel", "description": "可以再計算"}, {"label": "PDF", "description": "適合列印"},
                      {"label": "CSV", "description": "給其他系統匯入"}]}
NOTE = {"header": "備註", "question": "還有什麼要交代的？"}
