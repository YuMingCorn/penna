"""沒有上限的並行點必須是 0：scripts/arch_metrics.py 的 concurrency() 用 AST 找出每一個動態 asyncio.gather
（runtime/limits.py 以外）與每一個 ensure_future / create_task，後者要在 SPAWN_BOUNDS 裡寫明上限從哪裡來。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "arch_metrics.py"


def _metrics():
    spec = importlib.util.spec_from_file_location("arch_metrics", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("arch_metrics", module)
    spec.loader.exec_module(module)
    return module


def test_every_concurrent_site_has_a_bound():
    found = _metrics().concurrency()
    assert found["unbounded_site_list"] == [], "加上限（runtime/limits.py），或在 SPAWN_BOUNDS 寫明上限從哪裡來"
    assert found["gather_fanout"] == 0


def test_the_bound_list_has_no_stale_entries():
    assert _metrics().concurrency()["stale_spawn_bounds"] == []
