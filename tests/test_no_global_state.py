"""模組層級不能有會被改動的全域狀態（runtime/、context/、model/、task/）。

狀態屬於 agent 樹：RunConfig / RuntimeServices / AgentScope。模組層級只能放常數：
大寫名稱的字面值表、tuple、frozenset、MappingProxyType、編譯好的正規表示式、ContextVar、TypeVar、logger。
這個測試用 AST 掃原始碼，不 import 套件，所以新增一個模組層級的 list、dict、set、count()、defaultdict、
或 penna 自己的類別實例，立刻失敗。
"""

from __future__ import annotations

import ast
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "src" / "penna"
SCANNED = ("runtime", "context", "model", "task")

MUTABLE_CALLS = {"set", "list", "dict", "defaultdict", "deque", "OrderedDict", "count"}
ALLOWED_CALLS = {"frozenset", "tuple", "MappingProxyType", "compile", "ContextVar", "TypeVar", "getLogger", "namedtuple",
                 "NewType", "ParamSpec", "Path", "field", "Literal", "Timeout"}
MUTABLE_LITERALS = (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)


def _modules() -> list[Path]:
    return [py for sub in SCANNED for py in sorted((PKG / sub).rglob("*.py"))]


def _penna_classes() -> set[str]:
    return {node.name for py in sorted(PKG.rglob("*.py")) for node in ast.walk(ast.parse(py.read_text(encoding="utf-8")))
            if isinstance(node, ast.ClassDef)}


def _callee(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


def _targets(node: ast.Assign | ast.AnnAssign) -> list[str]:
    raw = node.targets if isinstance(node, ast.Assign) else [node.target]
    return [t.id for t in raw if isinstance(t, ast.Name)]


def violations(source: str, penna_classes: set[str]) -> list[str]:
    found = []
    for node in ast.parse(source).body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
            continue
        names = _targets(node)
        if not names or names == ["__all__"]:
            continue
        value = node.value
        if isinstance(value, ast.Call):
            callee = _callee(value)
            if callee in ALLOWED_CALLS:
                continue
            if callee in MUTABLE_CALLS or callee in penna_classes:
                found.append(f"line {node.lineno}: {', '.join(names)} = {callee}(...)")
        elif isinstance(value, MUTABLE_LITERALS):
            if not all(name.isupper() for name in names):
                found.append(f"line {node.lineno}: {', '.join(names)} is a mutable literal under a name that is not UPPER_CASE")
    return found


def test_runtime_context_model_and_task_modules_have_no_module_level_mutable_state():
    classes = _penna_classes()
    report = {py.relative_to(PKG).as_posix(): v for py in _modules() if (v := violations(py.read_text(encoding="utf-8"), classes))}
    assert not report, "module-level state belongs in RuntimeServices, AgentScope or RunConfig:\n" + "\n".join(
        f"  {path}: {item}" for path, items in report.items() for item in items)


def test_the_scan_catches_each_forbidden_form_and_lets_constants_through():
    classes = {"Widget"}
    bad = [
        "_cache = {}\n",
        "registry = []\n",
        "seen: set[str] = set()\n",
        "from itertools import count\n_ids = count(1)\n",
        "import itertools\nIDS = itertools.count()\n",
        "from collections import defaultdict\ntotals = defaultdict(int)\n",
        "from collections import deque\nrecent = deque()\n",
        "shared = Widget()\n",
        "_state = {k: 0 for k in 'ab'}\n",
        "table = dict(a=1)\n",
        "CACHE = dict()\n",
        "ITEMS = list()\n",
    ]
    for source in bad:
        assert violations(source, classes), source
    good = [
        "TABLE = {'a': 1}\n",
        "NAMES = ['a', 'b']\n",
        "PAIRS = ('a', 'b')\n",
        "KINDS = frozenset({'a'})\n",
        "from types import MappingProxyType\nVIEW = MappingProxyType({'a': 1})\n",
        "import re\nRX = re.compile('x')\n",
        "from contextvars import ContextVar\nCURRENT = ContextVar('c', default=None)\n",
        "import logging\nlog = logging.getLogger(__name__)\n",
        "from typing import TypeVar\nT = TypeVar('T')\n",
        "__all__ = ['a']\n",
        "x = 3\n",
    ]
    for source in good:
        assert not violations(source, classes), source
