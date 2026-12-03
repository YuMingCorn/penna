"""把 Settings 頁與 /context 畫成純文字，不必開終端機就能檢查版面。

用法：uv run python .claude/tools/render_panel.py [--width 100] [--height 26] [--keys "right,down,enter"]
在暫存資料夾建一個測試用 App（假模型），寫兩個假的對話存檔讓 Stats 有資料。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from agent_harness.cli.commands import dispatch
from agent_harness.tests.test_cov_cli_commands import make_app, out


def plain(frags) -> str:
    return "".join(t for _, t in frags)


class Layer:
    is_interactive_tty = True

    def __init__(self, keys: list[str], width: int, height: int) -> None:
        self.keys, self.width, self.height = keys, width, height

    async def open_panel(self, panel) -> bool:
        print(f"===== 開啟：{panel.tab} =====")
        print(plain(panel.render(self.width, self.height)))
        for k in self.keys:
            panel.handle(k)
            print(f"\n===== 按下 {k!r} → 分頁 {panel.tab} =====")
            print(plain(panel.render(self.width, self.height)))
            if panel.closed:
                break
        return True


def seed_sessions(work: Path) -> None:
    d = work / ".agent" / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    for sid, n in (("20261201-101010-aaaaaa", 3), ("20261203-090909-bbbbbb", 5)):
        lines = []
        for i in range(n):
            lines.append({"kind": "message", "message": {"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c{i}", "type": "function", "function": {"name": "Read" if i % 2 else "Bash", "arguments": "{}"}}]}})
            lines.append({"kind": "event", "event": {"type": "done", "agent": "lead", "final_text": "", "stop_reason": "end_turn",
                                                     "turns": 2, "usage": {"prompt_tokens": 1200, "completion_tokens": 300},
                                                     "duration_s": 4.2}})
        (d / f"{sid}.jsonl").write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--width", type=int, default=100)
    ap.add_argument("--height", type=int, default=26)
    ap.add_argument("--keys", default="down,down,enter,right,right,right,right,escape")
    ap.add_argument("--command", default="/config")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        seed_sessions(work)
        app = make_app(work, input_layer=Layer([k if k != "space" else " " for k in a.keys.split(",") if k], a.width, a.height))
        app.session.append({"role": "user", "content": "幫我看一下 README"})
        app.session.append({"role": "assistant", "content": "好的，" * 400})
        await dispatch(a.command, app)
        print("\n===== 指令輸出 =====")
        print(out(app))
        app.input_layer = None
        app.console.file.truncate(0)
        app.console.file.seek(0)
        await dispatch("/context", app)
        print("===== /context =====")
        print(out(app))


if __name__ == "__main__":
    asyncio.run(main())
