"""在真的 Windows 虛擬終端機（ConPTY）裡驗證「請求執行中打字」：中途指示、確認選單不被誤答。

用法（pywinpty 與 pyte 不裝進共用的 venv，用 uv 的離線快取）：
  uv run --offline --no-project --with pywinpty --with pyte python .claude/tools/conpty_steer.py [A|B|all]

不呼叫真的模型：用 .agent/skills/verify-giga/scripts/vg_stub.py 的 ScriptedStub（只讀使用）當模型伺服器。
子行程用共用 venv 的 python，PYTHONPATH 指向這個 worktree，並印出子行程實際載入的 agent_harness 路徑。
  A  第一輪跑一個要 6 秒的 Bash（bypassPermissions）；跑到一半打一行字、按 Enter；
     檢查 stub 收到的「下一個請求」帶著 <user-steering> 與那行字。
  B  第一輪跑 sleep（規則允許），第二輪要寫檔（需要確認）。使用者在確認選單跳出來的前後還在打字，
     之後又按 y 與 Enter：檢查沒有誤答、草稿還在，停手之後按 n 才算拒絕。
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

import pyte
from winpty import PtyProcess

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".agent" / "skills" / "verify-giga" / "scripts"))
from vg_stub import ScriptedStub  # noqa: E402

PY = Path(os.environ.get("GIGA_PY", r"D:\Projects\agent_harness\.venv\Scripts\python.exe"))
ROWS, COLS = 30, 110


class Term:
    """ConPTY 子行程 + pyte 虛擬螢幕；記下每次送出的按鍵與時間。"""

    def __init__(self, argv: list[str], cwd: Path, env: dict) -> None:
        self.p = PtyProcess.spawn(argv, cwd=str(cwd), env=env, dimensions=(ROWS, COLS))
        self.screen = pyte.Screen(COLS, ROWS)
        self.stream = pyte.Stream(self.screen)
        self.raw = ""
        self.lock = threading.Lock()
        self.t0 = time.time()
        self.keylog: list[tuple[float, str]] = []
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        while True:
            try:
                data = self.p.read(4096)
            except EOFError:
                return
            with self.lock:
                self.raw += data
                self.stream.feed(data)

    def lines(self) -> list[str]:
        with self.lock:
            return [ln.rstrip() for ln in self.screen.display]

    def text(self) -> str:
        return "\n".join(self.lines())

    def wait(self, needle: str, timeout: float = 20.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if needle in self.text():
                return True
            time.sleep(0.1)
        return False

    def send(self, keys: str, pause: float = 0.3) -> None:
        self.keylog.append((round(time.time() - self.t0, 2), keys))
        self.p.write(keys)
        time.sleep(pause)

    def type(self, text: str, gap: float = 0.08) -> None:
        for ch in text:
            self.send(ch, gap)

    def snap(self, label: str, full: bool = False) -> None:
        """full=True：印整個畫面（含空白列，列號在左），才看得出輸入框與工具列之間有沒有空白帶。"""
        size = f"，完整 {ROWS} 列" if full else ""
        print(f"--- 畫面（{label}，t={time.time() - self.t0:.1f}s{size}）---")
        if full:
            print("\n".join(f"{i:2d}|{ln}" for i, ln in enumerate(self.lines())))
        else:
            print("\n".join([ln for ln in self.lines() if ln.strip()][-14:]))
        print("---")


def clean_env(home: Path, base_url: str, extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_", "OPENAI_", "GIGA_", "PYTHON"))}
    env.update(PYTHONUTF8="1", PYTHONPATH=str(ROOT), OPENAI_BASE_URL=base_url, OPENAI_API_KEY="stub-not-a-key",
               AGENT_MODEL="stub", GIGA_HOME=str(home), AGENT_CONTEXT_TOKENS="32768", HOME=str(home),
               USERPROFILE=str(home))
    env.update(extra or {})
    return env


def loaded_path(env: dict) -> str:
    import subprocess
    out = subprocess.run([str(PY), "-c", "import agent_harness; print(agent_harness.__file__)"], env=env,
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


class Check:
    def __init__(self) -> None:
        self.ok = True

    def __call__(self, label: str, cond: bool) -> None:
        self.ok &= bool(cond)
        print(("PASS " if cond else "FAIL ") + label)


def run_giga(scenario, turns: list[dict], mode: str, settings: dict | None = None) -> bool:
    stub = ScriptedStub(turns)
    base_url = stub.start()
    check = Check()
    with tempfile.TemporaryDirectory() as tmp:
        work, home = Path(tmp) / "work", Path(tmp) / "home"
        work.mkdir()
        home.mkdir()
        if settings is not None:
            (work / ".agent").mkdir()
            (work / ".agent" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        env = clean_env(home, base_url)
        path = loaded_path(env)
        print(f"子行程載入的 agent_harness：{path}")
        check("agent_harness 來自這個 worktree", path.lower().startswith(str(ROOT).lower()))
        t = Term([str(PY), "-m", "agent_harness", "--trust", "--mode", mode], work, env)
        try:
            check("啟動完成（看到 > 提示）", t.wait(">", 40))
            time.sleep(1.0)
            scenario(t, stub, check, work)
        finally:
            try:
                t.send("/exit\r", 1.0)
                t.p.terminate(force=True)
            except Exception:  # noqa: BLE001
                pass
            stub.stop()
        print("按鍵與時間：", t.keylog)
    return check.ok


def scenario_a(t: Term, stub: ScriptedStub, check: Check, work: Path) -> None:
    t.send("請跑一個要 6 秒的指令\r", 0.2)
    check("工具開始執行（畫面出現 Bash）", t.wait("Bash(", 15))
    time.sleep(1.0)
    t.snap("工具執行中，還沒打字")
    t.type("改用 tab 縮排")
    t.snap("工具執行中，輸入框有字（還沒按 Enter）")
    t.snap("同一刻的完整畫面（含空白列）", full=True)
    check("輸入框在畫面上而且看得到打的字", "改用 tab 縮排" in t.text())
    rows = t.lines()
    arrow = max(i for i, ln in enumerate(rows) if ln.startswith("↳"))
    hint = max(i for i, ln in enumerate(rows) if ln.startswith("請求執行中"))
    check("請求執行中狀態列還看得到（在輸入框底下的工具列上）",
          any("in /" in ln and "out" in ln and "ctx" in ln for ln in rows[arrow + 1:hint]))
    t.send("\r", 0.8)
    t.snap("按下 Enter 之後")
    check("畫面有「已排入」的確認行", "已排入" in t.text() and "改用 tab 縮排" in t.text())
    check("第二輪回覆出現", t.wait("第二輪：收到", 40))
    check("請求結束", t.wait("完成", 15))
    time.sleep(0.5)
    t.snap("請求結束")
    reqs = [r for r in stub.requests if not r["aux"]]
    print("stub 收到的請求：", json.dumps([{k: r[k] for k in ("n", "roles", "last_role", "last_excerpt")} for r in reqs],
                                       ensure_ascii=False, indent=1))
    check("stub 收到兩個請求", len(reqs) == 2)
    if len(reqs) >= 2:
        check("下一個請求的最後一則是 user 訊息，內有 <user-steering> 與使用者打的字",
              reqs[1]["last_role"] == "user" and "<user-steering>" in reqs[1]["last_excerpt"]
              and "改用 tab 縮排" in reqs[1]["last_excerpt"])


def scenario_b(t: Term, stub: ScriptedStub, check: Check, work: Path) -> None:
    t.send("先睡一下，再建立檔案\r", 0.2)
    check("sleep 開始執行", t.wait("Bash(", 15))
    time.sleep(1.0)
    typed, after_menu = "", 0
    for ch in "請順便看測試並回報結果再說":   # 每 0.45 秒一個字，一路打過確認選單跳出來的那一刻（sleep 約 5 秒後結束）
        t.send(ch, 0.45)
        typed += ch
        if "允許" in t.text():
            if after_menu == 0:
                t.snap("確認選單剛跳出來，使用者還在打字")
            after_menu += 1
            if after_menu == 3:
                break
    check("確認選單跳出來了（Write 需要確認）", after_menu > 0)
    print("使用者打的字：", typed)
    t.send("y", 0.1)                         # 還在打字：y 是「yes」的 y
    t.send("\r", 0.3)                        # Enter 是想送出那句話
    time.sleep(0.8)
    target = work / "live_check.txt"
    check("沒有被誤答：檔案還沒建立、選單還在", (not target.exists()) and "允許" in t.text())
    t.snap("按了 y 與 Enter 之後（選單應該還在）")
    time.sleep(1.0)                          # 停手夠久
    t.send("n", 1.2)
    t.snap("按 n 之後")
    check("n 才是回答：拒絕、檔案沒建立", not target.exists())
    draft = typed + "y"
    check("選單收起後輸入框（↳）回來，草稿（含選單出現後打的字與被吞掉的 y）都還在", f"↳ {draft}" in t.text())
    t.snap("輸入框回來時的完整畫面（畫面已滿，看輸入框與工具列之間有沒有空白帶）", full=True)
    rows = t.lines()
    arrow = max(i for i, ln in enumerate(rows) if ln.startswith("↳"))
    hint = max(i for i, ln in enumerate(rows) if ln.startswith("請求執行中"))
    check("輸入框與工具列之間沒有空白帶（只隔狀態列那一行）", hint - arrow <= 2)
    t.send("\r", 1.0)
    t.snap("按 Enter 送出草稿")
    check("草稿被排入（請求還在跑，所以是中途指示）", "已排入" in t.text())
    check("最後一輪回覆出現", t.wait("收到排入的指示", 40))
    time.sleep(0.5)
    reqs = [r for r in stub.requests if not r["aux"]]
    print("stub 收到的請求：", json.dumps([{k: r[k] for k in ("n", "roles", "last_role", "last_excerpt")} for r in reqs],
                                       ensure_ascii=False, indent=1))
    check("最後一個請求帶著 <user-steering> 與完整草稿",
          len(reqs) == 4 and "<user-steering>" in reqs[3]["last_excerpt"] and draft in reqs[3]["last_excerpt"])


def scenario_c(t: Term, stub: ScriptedStub, check: Check, work: Path) -> None:
    t.send("請跑一個很久的指令\r", 0.2)
    check("工具開始執行", t.wait("Bash(", 15))
    time.sleep(1.0)
    t.send("\x04", 0.6)                      # 空行上的 Ctrl-D（一般提示上這會結束 giga）
    t.snap("請求執行中，空的輸入框按 Ctrl-D")
    check("Ctrl-D 只出現提示，giga 還活著", "Ctrl-D 不會結束" in t.text() and t.p.isalive())
    t.type("/us")
    t.snap("輸入框裡打 /us（斜線指令補全）")
    t.send("\x15", 0.3)                      # Ctrl-U：清掉 /us
    t.type("草稿")
    t.send("\x03", 1.5)                      # Ctrl-C：在原始模式下是按鍵，不是 SIGINT
    t.snap("請求執行中按 Ctrl-C")
    check("Ctrl-C 中斷這次請求", t.wait("已中斷", 10))
    check("回到主提示，giga 還活著", t.p.isalive() and t.wait("\n>", 5) or t.text().rstrip().splitlines()[-1].startswith(">"))
    check("沒送出的草稿帶到主提示", any(ln.startswith(">") and "草稿" in ln for ln in t.lines()))


C_TURNS = [{"tool_calls": [{"name": "Bash", "arguments": {"command": "sleep 30"}}]}, {"text": "不會走到這裡。"}]
A_TURNS =[{"tool_calls": [{"name": "Bash", "arguments": {"command": "sleep 6"}}]}, {"text": "第二輪：收到。"}]
B_TURNS = [
    {"tool_calls": [{"name": "Bash", "arguments": {"command": "sleep 5"}}]},
    {"tool_calls": [{"name": "Write", "arguments": {"file_path": "live_check.txt", "content": "hi\n"}}]},
    {"tool_calls": [{"name": "Bash", "arguments": {"command": "sleep 4"}}]},   # 拒絕之後請求還要再跑幾秒
    {"text": "收到排入的指示。"},
]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")      # 預設的 cp950 印不出 ⏺ ↳ 等字元
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    results = []
    if which in ("A", "all"):
        print("===== 情境 A：工具執行中打字，下一輪帶 <user-steering> =====")
        results.append(run_giga(scenario_a, A_TURNS, "bypassPermissions"))
    if which in ("B", "all"):
        print("===== 情境 B：確認選單在使用者打字時跳出來 =====")
        results.append(run_giga(scenario_b, B_TURNS, "default", {"permissions": {"allow": ["Bash(sleep *)"]}}))
    if which in ("C", "all"):
        print("===== 情境 C：請求執行中的 Ctrl-D 與 Ctrl-C =====")
        results.append(run_giga(scenario_c, C_TURNS, "bypassPermissions"))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
