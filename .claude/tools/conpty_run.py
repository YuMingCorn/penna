"""在真的 Windows 虛擬終端機（ConPTY）裡啟動 penna，按鍵操作 Settings 頁，檢查畫面與寫入的設定檔。

用法：uv run --with pywinpty python .claude/tools/conpty_run.py [--tui]
不會呼叫模型：只打斜線指令。模型名稱給固定值，端點指向不存在的位址。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

from winpty import PtyProcess

ROOT = Path(__file__).resolve().parents[2]
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[=>()][0-9A-Za-z]?")


class Term:
    def __init__(self, argv: list[str], cwd: Path, env: dict) -> None:
        self.p = PtyProcess.spawn(argv, cwd=str(cwd), env=env, dimensions=(40, 120))
        self.buf = ""
        self.lock = threading.Lock()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        while True:
            try:
                data = self.p.read(4096)
            except EOFError:
                return
            with self.lock:
                self.buf += data

    def text(self) -> str:
        with self.lock:
            return ANSI.sub("", self.buf)

    def mark(self) -> int:
        with self.lock:
            return len(self.buf)

    def since(self, mark: int) -> str:
        with self.lock:
            return ANSI.sub("", self.buf[mark:])

    def wait(self, needle: str, mark: int = 0, timeout: float = 20) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if needle in self.since(mark):
                return True
            time.sleep(0.1)
        return False

    def send(self, keys: str, pause: float = 0.35) -> None:
        self.p.write(keys)
        time.sleep(pause)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tui", action="store_true")
    a = ap.parse_args()
    from penna.context.config import CONFIG_SPECS

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        env = dict(os.environ, AGENT_MODEL="fake-model", OPENAI_BASE_URL="http://127.0.0.1:9/v1",
                   AGENT_BASE_URL="http://127.0.0.1:9/v1", PYTHONUTF8="1", PYTHONPATH=str(ROOT))
        argv = [sys.executable, "-m", "penna", "--trust"] + (["--tui"] if a.tui else ["--no-tui"])
        t = Term(argv, work, env)
        ok = True

        def check(label: str, cond: bool) -> None:
            nonlocal ok
            ok &= cond
            print(("PASS " if cond else "FAIL ") + label)

        check("啟動完成", t.wait(">", timeout=40))
        time.sleep(1.5)
        m = t.mark()
        t.send("/config\r", 1.5)
        check("/config 開啟 Settings 頁並停在 Config 分頁", t.wait("Config 設定", m) and t.wait("repetition_guard", m))
        down = list(CONFIG_SPECS).index("repetition_guard")
        t.send("\x1b[B" * down, 0.8)
        m = t.mark()
        t.send("\r", 1.0)                                # 切換 repetition_guard
        check("Enter 切換開關並顯示結果", t.wait("已寫入 local", m, 8))
        keys = list(CONFIG_SPECS)
        t.send("\x1b[A" * (down - keys.index("temperature")), 0.8)   # ↑ 到 temperature
        m = t.mark()
        t.send("\r", 0.5)                                # 進入編輯
        t.send("\x15", 0.3)                              # Ctrl-U 清空
        t.send("0.8", 0.3)
        t.send("\x7f", 0.3)                              # Backspace
        t.send("7", 0.3)
        t.send("\r", 1.0)
        check("文字編輯（Ctrl-U、打字、Backspace、Enter）寫入 temperature=0.7", t.wait("temperature = 0.7", m, 8))
        t.send("\x1b[B" * (keys.index("profile") - keys.index("temperature")), 0.8)
        m = t.mark()
        t.send("\r", 0.5)                                # 開選擇器
        t.send("\x1b[C", 0.5)                            # → office
        t.send("\x1b", 1.0)                              # Esc：不寫入
        check("選擇器按 Esc 不寫入", "profile =" not in t.since(m))
        m = t.mark()
        t.send("\r", 0.5)
        t.send("\x1b[C", 0.5)
        t.send("\r", 1.0)
        check("選擇器按 Enter 才寫入 profile=office", t.wait("profile = office", m, 8))
        m = t.mark()
        t.send("\x1b[C", 1.0)                            # → Usage
        check("→ 切到 Usage 分頁", t.wait("壓縮門檻", m, 8))
        m = t.mark()
        t.send("\x1b", 1.5)                              # Esc 關閉
        check("Esc 關閉並印出修改摘要", t.wait("已修改設定（local）", m, 8))
        check("打的字沒有漏進輸入框", "> 0.8" not in t.text() and "> 7" not in t.text())
        saved = work / ".agent" / "settings.local.json"
        data = json.loads(saved.read_text(encoding="utf-8")) if saved.exists() else {}
        conf = data.get("config", {})
        check("設定檔寫入 repetition_guard=false、temperature=0.7、profile=office",
              conf.get("repetition_guard") is False and conf.get("temperature") == 0.7 and conf.get("profile") == "office")
        m = t.mark()
        t.send("/context\r", 2.0)
        check("/context 畫出格子圖", t.wait("剩餘空間", m, 10) and "⛁" in t.since(m) and "⛶" in t.since(m))
        with t.lock:
            raw = t.buf[m:]
        colours = set(re.findall(r"\x1b\[([0-9;]*)m⛁", raw))
        check(f"⛁ 依類別有不同顏色（{len(colours)} 種色碼）", len(colours) >= 2)
        check("標題列下面直接是格子", "依類別估計的 token 用量" in t.since(m))
        t.send("/exit\r", 2.0)
        try:
            t.p.terminate(force=True)
        except Exception:  # noqa: BLE001
            pass
        if not ok:
            print("----- 畫面最後 3000 字 -----")
            print(t.text()[-3000:])
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
