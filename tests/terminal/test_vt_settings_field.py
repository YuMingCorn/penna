"""Settings 頁文字欄位的按鍵（VT 路徑）：管線輸入送 VT 序列，各平台都跑，不需要真的終端機。

每個測試在 model 欄位（預填 a）打 b，變成 ab，送出一個按鍵序列，最後打 c 當哨兵，檢查欄位內容與是否還在編輯。
哨兵出現了，代表前面的按鍵都處理完了，所以不必靠固定的 sleep 等逾時。

規格要求：這些按鍵不可以把亂碼打進欄位、不可以取消編輯；方向鍵與詞跳轉要移動游標。
目前欄位是一個沒有游標位置的字串（cli/panel.py 的 editing），所以全部是已知的失敗。
Phase 2 改用 prompt_toolkit 的 Buffer 之後會 XPASS，到時把標記拿掉。
"""

from __future__ import annotations

import pytest

from .keys import ALT_B, ALT_LEFT, CTRL_LEFT, DELETE, LEFT, UNKNOWN_CSI
from .vt import require, settings_panel

PHASE2 = pytest.mark.xfail(strict=True, raises=AssertionError, reason="Phase 2: panel field has no cursor")

# (名稱, 送出的序列, 打完哨兵 c 之後欄位應該是什麼)
CASES = [
    pytest.param("ctrl+left", CTRL_LEFT, "cab", id="ctrl+left", marks=PHASE2),       # 目前量到 ab[1;5Dc
    pytest.param("alt+b", ALT_B, "cab", id="alt+b", marks=PHASE2),                    # 目前整個編輯被取消
    pytest.param("alt+left", ALT_LEFT, "cab", id="alt+left", marks=PHASE2),           # 目前整個編輯被取消
    pytest.param("delete", DELETE, "abc", id="delete-at-end", marks=PHASE2),           # 目前量到 ab[3~c
    pytest.param("unknown", UNKNOWN_CSI, "abc", id="unknown-csi", marks=PHASE2),       # 目前整個編輯被取消
    pytest.param("left", LEFT, "acb", id="plain-left", marks=PHASE2),                  # 目前沒有作用，c 接在尾端
]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,sequence,expected", CASES)
async def test_editing_keys_in_the_settings_text_field(tmp_path, name, sequence, expected):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send("b")
        require(await page.wait(lambda: page.field() == "ab"), page.screen())

        await page.send(sequence + "c")
        # 哨兵 c 出現在欄位裡，或編輯已經被取消（那時 c 不會出現），兩種情況都表示按鍵處理完了
        await page.wait(lambda: not page.editing or "c" in (page.field() or ""))

        # 唯一預期會失敗的斷言放最後：還在編輯，而且欄位內容和預期完全一致
        assert (page.editing, page.field()) == (True, expected)
