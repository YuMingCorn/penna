"""工具參數的結構驗證（純函式，沒有 I/O）：模型給的參數對照工具宣告的 JSON Schema，先做寬鬆轉型，再報告明確的不符。

validate_args(schema, args) → (轉型後的參數, 錯誤清單)；args 本身不會被改動，錯誤清單是空的就表示可以執行。
檢查範圍：required 欄位、頂層屬性的 type 與 enum、陣列元素的 type 與 enum（只看一層，不往元素內部再展開）。

寬鬆轉型（只依 schema 宣告的型別，本機模型常犯的錯）：
  integer / number   "5" → 5、"2.5" → 2.5；5.0 → 5（integer）
  boolean            "true" / "false"（不分大小寫）→ True / False
  string             數字 → 文字（編號、版本這類無損轉換）；字串欄位本身絕不當 JSON 解析
  array              內容是 JSON 陣列的字串 → 解析；單一值 → [值]
  object             內容是 JSON 物件的字串 → 解析
Python 的 True 是 int：integer / number 一律不收布林。
null 一律原樣放行：欄位寫 null 多半是「沒給」，必要欄位的空值由工具自己回報（例如 "questions is required"）。

MCP 伺服器給的是任意 JSON Schema：含 $ref、anyOf、oneOf、allOf、not、if、const 的欄位，type 是清單或不認得的名稱，
或根本沒有 type 的欄位，一律放行；只有 type 是單一個已知名稱時才判定不符。
整段 JSON 文字的修補（markdown 圍欄、尾隨逗號、雙重編碼）不在這裡：那是 model.client.repair_tool_json 的事。
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

KNOWN_TYPES = frozenset({"string", "integer", "number", "boolean", "array", "object", "null"})
OPAQUE_KEYS = ("$ref", "anyOf", "oneOf", "allOf", "not", "if", "then", "else", "const")   # 出現就整層放行
SHOWN_CHARS = 60      # 錯誤訊息裡引用模型原值的最大字元數
SHOWN_ENUM = 8        # 錯誤訊息裡列出的 enum 選項上限
_INT_RX = re.compile(r"[+-]?[0-9]+")
_NUM_RX = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _show(value: Any) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (ValueError, RecursionError):   # 巢狀過深：只說型別
        return f"<{type(value).__name__}>"
    return text if len(text) <= SHOWN_CHARS else text[:SHOWN_CHARS - 1] + "…"


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parsed(text: str, opener: str) -> Any:
    """字串（去掉前後空白）以 opener 開頭時當 JSON 解析；解析失敗回傳 None。"""
    s = text.strip()
    if not s.startswith(opener):
        return None
    try:
        return json.loads(s)
    except (ValueError, RecursionError):   # 巢狀過深的文字也算解析失敗
        return None


def _fit(kind: str, value: Any) -> tuple[bool, Any]:
    """value 本來就是 kind，或能無損轉成 kind：回傳 (True, 轉好的值)；否則 (False, value)。"""
    if kind == "string":
        if isinstance(value, str):
            return True, value
        if _is_number(value) and math.isfinite(value):
            return True, str(value)
    elif kind == "integer":
        if isinstance(value, bool):
            return False, value
        if isinstance(value, int):
            return True, value
        if isinstance(value, float) and value.is_integer():
            return True, int(value)
        if isinstance(value, str):
            s = value.strip()
            if _INT_RX.fullmatch(s):
                return True, int(s)
            if _NUM_RX.fullmatch(s) and math.isfinite(f := float(s)) and f.is_integer():
                return True, int(f)
    elif kind == "number":
        if _is_number(value):
            return True, value
        if isinstance(value, str):
            s = value.strip()
            if _INT_RX.fullmatch(s):
                return True, int(s)
            if _NUM_RX.fullmatch(s) and math.isfinite(f := float(s)):
                return True, f
    elif kind == "boolean":
        if isinstance(value, bool):
            return True, value
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            return True, value.strip().lower() == "true"
    elif kind == "array":
        if isinstance(value, list):
            return True, value
        found = _parsed(value, "[") if isinstance(value, str) else None
        return True, found if isinstance(found, list) else [value]
    elif kind == "object":
        if isinstance(value, dict):
            return True, value
        found = _parsed(value, "{") if isinstance(value, str) else None
        if isinstance(found, dict):
            return True, found
    elif kind == "null":
        return value is None, value
    return False, value


def _same(a: Any, b: Any) -> bool:
    """enum 比對：True 不等於 1。"""
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def _understood(schema: Any) -> bool:
    return isinstance(schema, dict) and not any(k in schema for k in OPAQUE_KEYS)


def _check(schema: Any, value: Any, path: str, items_too: bool) -> tuple[Any, list[str]]:
    """一個值對一個欄位 schema：回傳 (轉型後的值, 錯誤)。items_too：陣列要不要再檢查元素（只有頂層屬性要）。"""
    if value is None or not _understood(schema):
        return value, []
    kind = schema.get("type")
    if kind is not None and not (isinstance(kind, str) and kind in KNOWN_TYPES):
        return value, []   # type 是清單或不認得的名稱
    if kind is not None:
        try:
            ok, fitted = _fit(kind, value)
        except (ValueError, OverflowError, RecursionError):   # 超過 4300 位的數字字串、大到不能轉的整數、巢狀過深的 JSON
            ok, fitted = False, value
        if not ok:
            return value, [f"{path}: expected {kind}, received {_show(value)}"]
        value = fitted
    errors: list[str] = []
    items = schema.get("items")
    if kind == "array" and items_too and _understood(items):
        fitted = []
        for i, element in enumerate(value):
            element, problems = _check(items, element, f"{path}[{i}]", False)
            fitted.append(element)
            errors += problems
        value = fitted
    enum = schema.get("enum")
    if isinstance(enum, list) and not any(_same(value, e) for e in enum):
        shown = ", ".join(_show(e) for e in enum[:SHOWN_ENUM]) + (", …" if len(enum) > SHOWN_ENUM else "")
        errors.append(f"{path}: expected one of {shown}, received {_show(value)}")
    return value, errors


def validate_args(schema: dict, args: dict) -> tuple[dict, list[str]]:
    """參數對照工具的 JSON Schema：回傳 (套用寬鬆轉型後的新 dict, 錯誤字串清單)。"""
    if not isinstance(schema, dict) or not isinstance(args, dict):
        return args, []
    props = schema.get("properties")
    props = props if isinstance(props, dict) else {}
    required = schema.get("required")
    required = [k for k in required if isinstance(k, str)] if isinstance(required, list) else []
    errors: list[str] = []
    missing = [k for k in required if k not in args]
    if missing:
        def named(key: str) -> str:
            kind = props[key].get("type") if isinstance(props.get(key), dict) else None
            return f"{key} ({kind})" if isinstance(kind, str) else key

        errors.append(f"missing required argument(s): {', '.join(named(k) for k in missing)}")
    out = dict(args)
    for key, value in args.items():
        out[key], problems = _check(props.get(key), value, key, True)
        errors += problems
    return out, errors
