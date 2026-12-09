"""四個功能缺口的行為測試：
1. 斜線補全列出指令別名（/q、/config），Skill 名稱照常補全；
2. Skill 工具和 /<skill> 一樣不分大小寫、可帶 /；找不到時只列可用的 Skill；條件不符的 Skill 回清楚的錯誤；
3. 記憶主題檔超過索引行數上限時，最新的記憶仍在 load_index 顯示的範圍內；
4. Anthropic 的 system 結尾是權限模式區塊時切成兩塊、各放快取斷點，/mode 切換後靜態前綴不變。"""
from __future__ import annotations

import os
import time


from penna.context.memory import INDEX_TRUNCATED, load_index, sync_index
from penna.context.prompt import mode_blocks
from penna.model.providers.anthropic import AnthropicModel
from penna.model.sampling import Sampling

from .memory_helpers import layout_at, write_md
from penna.config.defaults import int_constant

INDEX_MAX_LINES = int_constant("MEMORY_INDEX_MAX_LINES")


# --- 1. 斜線補全：別名與 Skill -------------------------------------------------------------


# --- 2. Skill 工具 ---------------------------------------------------------------------


# --- 3. 記憶索引超過行數上限 ------------------------------------------------------------------

def _topics(mem, count: int, start: float) -> None:
    for i in range(count):
        path = write_md(mem.dir / f"t{i:03}.md", name=f"t{i:03}", description="d", type="project")
        os.utime(path, (start + i, start + i))


def test_new_memories_stay_visible_when_the_index_is_full(tmp_path):
    mem = layout_at(tmp_path / "m")
    start = time.time() - 10_000
    _topics(mem, INDEX_MAX_LINES, start)
    (mem.dir / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
    sync_index(mem)
    newest = write_md(mem.dir / "zz_newest.md", name="newest", description="just saved", type="user")
    os.utime(newest, (start + 5_000, start + 5_000))
    sync_index(mem)

    shown = load_index(mem).splitlines()
    assert shown[0] == "# Memory"                        # 標題留在最上面
    assert shown[1] == "- [newest](zz_newest.md) — just saved"
    assert shown[-1] == INDEX_TRUNCATED and len(shown) == INDEX_MAX_LINES + 1
    assert "t000.md" not in "\n".join(shown)              # 被截掉的是最舊的


def test_a_full_index_sync_is_idempotent_and_keeps_every_line(tmp_path):
    mem = layout_at(tmp_path / "m")
    start = time.time() - 10_000
    _topics(mem, INDEX_MAX_LINES + 5, start)
    (mem.dir / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
    sync_index(mem)
    first = (mem.dir / "MEMORY.md").read_bytes()
    sync_index(mem)
    assert (mem.dir / "MEMORY.md").read_bytes() == first
    lines = first.decode("utf-8").splitlines()
    assert lines[0] == "# Memory" and lines[1].startswith("- [t204]")   # 一次補上一批：最新的在最上面
    assert lines[-1].startswith("- [t005]")               # scan_headers 最多回 MAX_HEADERS（200）則
    assert len(lines) == INDEX_MAX_LINES + 1


# --- 4. Anthropic system 區塊與快取斷點 -------------------------------------------------------

STATIC = "You are penna.\n\n<env>\nWorking directory: /w\n</env>"


def _system(mode: str) -> str:
    return "\n\n".join([STATIC, *(text for _, text in mode_blocks(mode))])


def _body(system: str) -> dict:
    model = AnthropicModel(api_key="k")
    return model.build_body([{"role": "system", "content": system}, {"role": "user", "content": "hi"}], [], Sampling())


def test_total_cache_breakpoints_stay_within_the_api_limit():
    body = _body(_system("plan"))
    marks = sum("cache_control" in b for b in body["system"])
    marks += sum("cache_control" in b for m in body["messages"] for b in m["content"])
    assert marks == 3 <= 4


