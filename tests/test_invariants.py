"""確定性核心的不變量：permission、context/compact、task/store、runtime/trace。

每條不變量都用 hypothesis 產生邊界輸入去打；紅隊找到的反例（A～F）與歷史修過的 bug 另外寫成固定案例，
之後改壞了會直接指出是哪一個。只測本機邏輯，不呼叫任何模型 API。
"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
from collections import Counter
from pathlib import Path

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from penna.context.compact import CompactionConfig, select_recent_tail, shrink_for_summary
from penna.context.session import Session
from penna.permission.bash_policy import NEVER_ALWAYS, bash_segments, is_read_only_bash
from penna.permission.engine import MODES
from penna.permission.rules import parse_rule
from penna.runtime import events as ev
from penna.runtime import trace as tr
from penna.runtime.loop import _compact, _Tokens
from penna.task.store import TaskError, TaskStore
from penna.tools import default_tools
from penna.utils.json_text import dumps_utf8_safe
from .agent_factory import make_agent, scoped_engine

T = default_tools()
BASH = T.get("Bash")
WD = Path(tempfile.mkdtemp()).resolve()
RANK = {"deny": 0, "ask": 1, "allow": 2}
# derandomize：每次跑同一批例子，失敗一定能重現（使用者要求可重複的測試）
FAST = settings(max_examples=300, deadline=None, derandomize=True, suppress_health_check=list(HealthCheck))

# ---- 產生 shell 指令 -----------------------------------------------------------------------

HEADS = ["ls", "cat", "grep", "rg", "find", "git", "env", "echo", "sort", "uniq", "tree", "rm", "mv", "less", "head",
         "date", "npm", "python", "bash", "sh", "cmd", "powershell", "xargs", "timeout", "nohup", "cd", "pip", "make",
         "pytest", "Get-ChildItem", "Write-Output", "Remove-Item", "dir", "type",
         # 路徑寫法、大小寫與 .exe、會執行其他指令的子指令：規則比對時要還原成真正的指令
         "/bin/rm", "C:/Windows/System32/cmd.exe", "RM.exe", "uv run", "npm exec", "npx", "poetry run",
         "docker exec c", "ssh host", "git -C .", "FOO=1 rm", "env X=1"]
WORDS = ["a.txt", "src", "tests/a.py", "-la", "-o", "out", "--pre", "./x.sh", "-exec", "rm", "-delete", "status", "log",
         "diff", "run", "build", "-n", "5", "foo", "FOO=1", "-u", "X", "-c", "/c", "-C", ".", ">", "2>", "2>&1",
         ">/dev/null", "(", ")", "$(rm x)", "`rm x`", "&", "|", ";", "&&", "||", "'a b'", "\"c(d)\"", "..", "../up",
         "/etc/passwd", "~", "~root", "$HOME", "%APPDATA%", "C:/Windows", ".env", ".git/hooks/x", "-fprint", "+!rm",
         "--ext-diff", "install", "-rf", "*", "*.txt", "?", "[a]", ".e*", "<", "{a,b}", "\\",
         "del", "Remove-Item", "/bin/rm", "\"rm -rf src\"", "'del x'", "start", "x=y"]
commands = st.builds(lambda h, ws: " ".join([h, *ws]), st.sampled_from(HEADS), st.lists(st.sampled_from(WORDS), max_size=6))


def verdict(mode: str, cmd: str, **rules) -> str:
    return scoped_engine(WD, mode, **rules).check(BASH, {"command": cmd}).verdict


# 測試自己的威脅模型（刻意不 import 產品的清單，免得跟著它一起漏）：這些程式會把後面的詞當成指令執行。
TEST_RUNNERS = {"bash", "sh", "cmd", "powershell", "xargs", "timeout", "nohup", "env", "npx", "ssh"}
TEST_RUNNER_SUBCOMMANDS = {("uv", "run"), ("npm", "exec"), ("poetry", "run"), ("docker", "exec")}


def _name(token: str) -> str:
    return re.split(r"[/\\]", token)[-1].lower().removesuffix(".exe")


def never_always_words(cmd: str) -> Counter:
    """會被執行的位置上，rm 這類永遠不給「一律允許」的指令各出現幾次。會被執行的位置：每一段的第一個詞
    （跳過 NAME=值），以及 TEST_RUNNERS 之後的每個詞（含引號裡的詞）。/bin/rm、RM.exe 都算 rm；
    mv a.txt del 的 del 是檔名，不算。"""
    found: Counter = Counter()
    for seg in re.split(r"\|\||&&|[;|\n&]", cmd):
        tokens = [t for t in re.split(r"[\s()`'\"<>$]+", seg) if t and not re.fullmatch(r"[A-Za-z_]\w*=.*", t)]
        for i, t in enumerate(tokens):
            runner = any(_name(p) in TEST_RUNNERS or (_name(p), q.lower()) in TEST_RUNNER_SUBCOMMANDS
                         for p, q in zip(tokens[:i], tokens[1:i + 1])) or any(_name(p) in TEST_RUNNERS for p in tokens[:i])
            if (i == 0 or runner) and _name(t) in NEVER_ALWAYS:
                found[_name(t)] += 1
    return found


# ---- permission ----------------------------------------------------------------------------

@FAST
@given(commands)
def test_plan_is_never_more_permissive_than_default(cmd):
    assert RANK[verdict("plan", cmd)] <= RANK[verdict("default", cmd)]


@FAST
@given(commands)
def test_plan_allows_only_read_only_commands(cmd):
    if verdict("plan", cmd) == "allow":
        assert is_read_only_bash(cmd)


@FAST
@given(commands, commands, st.sampled_from([" && ", " ; ", " | ", " || ", "\n"]))
def test_compound_is_read_only_only_if_every_part_is(a, b, sep):
    if is_read_only_bash(a + sep + b):
        assert is_read_only_bash(a) and is_read_only_bash(b)


@FAST
@given(commands, st.sampled_from(MODES))
def test_unscoped_deny_rule_wins_in_every_mode(cmd, mode):
    assert verdict(mode, cmd, deny=["Bash"]) == "deny"


@FAST
@given(commands, commands)
def test_always_rules_never_unlock_never_always_commands(shown, later):
    """「一律允許」記住的規則，不能放行使用者沒看過、會執行 rm 這類指令的命令（反例 A～D、F 的通則）。"""
    e = scoped_engine(WD, "default")
    rules = [str(r) for r in e.remember(BASH, {"command": shown})]
    assume(rules)
    before = scoped_engine(WD, "default").check(BASH, {"command": later}).verdict
    after = scoped_engine(WD, "default", allow=rules).check(BASH, {"command": later}).verdict
    if is_read_only_bash(later):
        return   # 唯讀指令不執行參數：ls del 的 del 是檔名
    if after == "allow" and before != "allow" and later.strip() != shown.strip():
        # 使用者看過的 rm 類詞（npm rm 的 rm）可以再出現；沒看過的（或多出來的）不行
        assert not (never_always_words(later) - never_always_words(shown)), (shown, rules, later)


@FAST
@given(commands)
def test_offered_rule_allows_the_command_it_was_offered_for(shown):
    """按下「一律允許」之後，同一個指令不會再問（npm run format 曾經在記住 npm run:* 之後又被問一次）。"""
    e = scoped_engine(WD, "default")
    assume(e.check(BASH, {"command": shown}).verdict == "ask")
    rules = e.suggest_rules(BASH, {"command": shown})
    assume(rules)
    e.remember(BASH, {"command": shown})
    assert e.check(BASH, {"command": shown}).verdict == "allow", (shown, [str(r) for r in rules])


@FAST
@given(commands)
def test_segments_skipped_as_read_only_are_allowed_on_their_own(cmd):
    """允許規則比對時跳過的唯讀段（_plain_read_only），單獨執行時本來就會放行。它是這一輪唯一放寬權限的改動，
    曾經讓 npm run:* 順便放行 cat .env，所以把它和真正的判定綁在一起。"""
    e = scoped_engine(WD, "default")
    for seg in bash_segments(cmd):
        if e.engine._plain_read_only(e.at, seg):
            assert verdict("default", seg) == "allow", seg


PROTECTED = [".git/hooks/pre-commit", ".git", "sub/.git/config", ".penna/settings.json", ".penna/skills/x/SKILL.md",
             ".env", ".env.local", "AGENTS.md", "sub/AGENTS.md", "agent.md", ".penna/memory/x.md", ".penna/newdir/x"]
VARIANTS = ["{}", "{}.", "{} ", "{}:stream", "{}::$DATA", "./{}"]


@FAST
@given(st.sampled_from(PROTECTED), st.sampled_from(VARIANTS), st.booleans(),
       st.sampled_from(["default", "acceptEdits", "auto"]), st.sampled_from(["Write", "Edit"]))
def test_protected_files_are_never_auto_allowed(path, variant, upper, mode, tool):
    """歷史修正 6426d6d、c75dafb、3b37bf5、d5d2144：大小寫、結尾的點與空白、資料流寫法都不能繞過。"""
    p = variant.format(path)
    p = p.upper() if upper else p
    e = scoped_engine(WD, mode)
    args = {"file_path": p, "content": "x", "old_string": "a", "new_string": "b"}
    assert e.check(T.get(tool), args).verdict != "allow"
    assert e.suggest_rules(T.get(tool), args) == []


@pytest.mark.parametrize("shown,later", [
    ("timeout 5 ls", "timeout 5 rm -rf src"),          # 反例 A
    ("timeout rm x", "timeout rm -rf src"),            # 反例 B
    ("xargs rm", "xargs rm -rf"),                      # 反例 B
    ("bash -c ls", "bash -c 'rm -rf src'"),            # 反例 C
    ("sh -c 'ls'", "sh -c 'rm -rf src'"),              # 反例 C
    ("powershell -c ls", "powershell -c Remove-Item src"),
    ("cmd /c dir", "cmd /c del x"),
    ("bash ./x.sh", "bash -c 'rm -rf src'"),
    ("git -C . status", "git -C . rm -rf src"),        # 反例 D
    ("git -C . status", "git -C . reset --hard"),      # 反例 D
    ("rm *.txt", "rm -rf src/important.txt"),          # 反例 F：記住的原文裡的 * 不能變成萬用字元
    ("env -u X rm x", "env -u X rm -rf src"),
    ("FOO=1 rm x", "FOO=1 rm -rf src"),               # 反例 G：開頭的 NAME=值 讓 rm 躲過檢查
    ("FOO=1 timeout 5 ls", "FOO=1 timeout 5 rm -rf src"),
    ("git", "git reset --hard"),
    # 審查找到的第二批：路徑寫法、純唯讀工具的前綴、會執行其他指令的子指令、藏在同一段裡的指令
    ("/bin/rm x", "/bin/rm x -rf src"),
    (r"C:\Windows\System32\cmd.exe /c dir", r"C:\Windows\System32\cmd.exe /c del x"),
    ("find ../up -name x", "find ../up -delete"),
    ("find ../up -name x", "find . -exec rm -rf src ;"),
    ("sort ../a", "sort -o f ../a"),
    ("uv run pytest", "uv run rm -rf src"),
    ("npm exec jest", "npm exec -- rm -rf src"),
    ("poetry run pytest", "poetry run rm x"),
    ("docker exec c ls", "docker exec c rm -rf /data"),
    ("ssh host ls", "ssh host rm -rf x"),
    ("ssh host ls", "ssh host 'rm -rf x'"),
    ("git ./x", "git reset --hard"),
    ("git x=y", "git reset --hard"),
    ("npm run test", "npm run test -- $(rm -rf src)"),
    ("npm run lint", "npm run lint & del x"),
    ("npm run build", "npm run build > .git/hooks/pre-commit"),
    # 第三批：會執行其他指令的子指令，名稱可以改寫成比對不到的樣子，或根本不在 NEVER_ALWAYS 裡
    ("uv run pytest", 'uv run r""m -rf src'),
    ("uv run pytest", "uv run ${X} -rf src"),
    ("uv run pytest", "uv run r* -rf src"),
    ("uv run pytest", "uv run git clean -fdx"),
    ("uv run pytest", "uv run mv src /tmp/x"),
    ("npx jest", "npx rimraf src"),
    ("make build", "make build SHELL=rm"),
    # 第四批：清單永遠列不完的執行器與直譯器，改用窄前綴處理
    ("bundle exec rspec", "bundle exec rm -rf src"),
    ("docker-compose run web ls", "docker-compose run web rm -rf /data"),
    ("python tests/x.py", "python -c \"__import__('shutil').rmtree('src')\""),
    ("node scripts/a.js", "node -e \"require('fs').rmSync('src',{recursive:true})\""),
    ("go run main.go", "go run evil.go"),
    ("npm run test", "npm run build"),
    # 第五批：選項寫在程式名稱前面的執行器、停在看不懂的詞上的前綴
    ("deno run -A x.ts", "deno run -A evil.ts"),
    ("nix run nixpkgs#hello", "nix run nixpkgs#coreutils -- rm -rf src"),
    ("docker compose exec -T web ls", "docker compose exec -T web rm -rf /data"),
    ("docker compose run --rm web sh", "docker compose run --rm web sh -c 'rm -rf /data'"),
    ("docker compose -f a.yml run web ls", "docker compose -f a.yml run web rm x"),
    ("docker -H h compose exec web ls", "docker -H h compose exec web rm x"),
    ("mise exec -- ls", "mise exec -- rm x"),
    ("direnv exec . ls", "direnv exec . rm x"),
    # Step 0：同一類執行器的其他寫法、決定 1 的測試指令、決定 2 的破壞性子指令
    ("mise x -- ls", "mise x -- rm x"),
    ("uv tool run --from x ruff", "uv tool run --from x rm x"),
    ("nix develop -c make", "nix develop -c rm -rf src"),
    ("pixi run -e dev ls", "pixi run -e dev rm x"),
    ("pytest -k a", "pytest --basetemp=src"),
    ("pytest -k a", "pytest -p evil_plugin"),
    ("pytest -k a", "pytest -c /tmp/x.ini"),
    ("pytest -k a", "pytest /etc"),
    ("pytest -k a", "pytest ../up"),
    ("pytest tests/a.py", "pytest tests/a.py --basetemp=src"),
    ("python -m pytest -q", "python -m pytest --rootdir=/"),
    ("pytest -k a", "pytest -k --basetemp=src"),          # 隨機抽樣找到：帶值選項後面接的是選項
    ("pytest -k a", "pytest -- --rootdir=/"),             # -- 之後的位置參數：= 後面的值也要在工作資料夾內
    ("go test ./...", "go test -exec rm ./..."),
    ("go test ./...", "go test -toolexec x ./..."),
    ("go test ./...", "go test github.com/evil/x"),
    ("npm test", "npm test --prefix /x"),               # 換成另一個資料夾的 package.json 測試腳本
    ("npm test", "npm test -w ../other"),
    ("npm test", "npm test --script-shell=evil"),
    ("npm t", "npm t --prefix /x"),                     # 別名
    ("npm test -- -t a", "npm test -- --config=/etc/x"),   # -- 之後交給專案的測試腳本：路徑仍不能在外面
    ("npm test -- -t a", "npm test -- ../up"),
    ("git push origin main", "git push origin main --force"),
    ("git push", "git push --delete origin main"),
    ("git clean -n", "git clean -fdx"),
    ("git reset HEAD~1", "git reset --hard HEAD~1"),
    ("git branch -a x", "git branch -D x"),
    ("git rm --cached a", "git rm -rf src"),
    ("terraform apply plan.out", "terraform apply -auto-approve"),
    ("rsync src/ dst/", "rsync src/ dst/ --delete"),
])
def test_always_counterexamples(shown, later):
    e = scoped_engine(WD, "default")
    e.remember(BASH, {"command": shown})
    assert e.check(BASH, {"command": later}).verdict != "allow", e.session_allow


@pytest.mark.parametrize("cmd,rule", [
    ("git commit -m 'x'", "Bash(git commit:*)"),
    ("npm run test -- -k a", "Bash(npm run test:*)"),
    ("ls && make build", "Bash(make build:*)"),
    ("pytest tests/test_a.py", "Bash(pytest:*)"),          # 決定 1：測試指令的一般用法給整個測試指令
    ("pytest -k a -x", "Bash(pytest:*)"),
    ("python -m pytest -q", "Bash(python -m pytest:*)"),
    ("go test ./...", "Bash(go test:*)"),
    ("npm test", "Bash(npm test:*)"),
    ("npm test -- -t a", "Bash(npm test:*)"),
    ("npm test --prefix /x", "Bash(npm test --prefix /x)"),   # 不在清單上的 npm 選項：只記整段原文
    ("pytest --cov=src", "Bash(pytest --cov=src)"),          # 不在清單上的選項：只記整段原文
    ("pytest tests/a.py --cov", "Bash(pytest tests/a.py --cov)"),
    ("go test github.com/x/y", "Bash(go test github.com/x/y:*)"),
    ("git push origin main", "Bash(git push origin main)"),   # 決定 2(b)：破壞性子指令只記整段原文
    ("git clean -n", "Bash(git clean -n)"),
    ("git reset HEAD~1", "Bash(git reset HEAD~1)"),
    ("git branch -D x", "Bash(git branch -D x)"),
    ("git rm --cached a.txt", "Bash(git rm --cached a.txt)"),
    ("terraform apply -auto-approve", "Bash(terraform apply -auto-approve)"),
    ("rsync src/ dst/", "Bash(rsync src/ dst/)"),
    ("FOO=1 git push", "Bash(FOO=1 git push)"),
    ("/usr/bin/git reset --soft", "Bash(/usr/bin/git reset --soft)"),
    ("docker compose -f a.yml run web ls", "Bash(docker compose -f a.yml run web ls)"),   # 子指令前夾選項的執行器
    ("docker -H h compose exec web ls", "Bash(docker -H h compose exec web ls)"),
    ("mise exec -- ls", "Bash(mise exec -- ls)"),
    ("mise x -- ls", "Bash(mise x -- ls)"),
    ("direnv exec . ls", "Bash(direnv exec . ls)"),
    ("uv tool run ruff", "Bash(uv tool run ruff)"),
    ("nix develop -c make", "Bash(nix develop -c make)"),
    ("docker compose up -d", "Bash(docker compose up:*)"),   # 不會執行其他指令的子指令：照常給前綴
    ("mise run build", "Bash(mise run build:*)"),
    ("python tests/x.py", "Bash(python tests/x.py:*)"),
    ("bundle exec rspec spec/a_spec.rb", "Bash(bundle exec rspec spec/a_spec.rb)"),   # 執行器：只記整段原文
    ("FOO=1 npm run build", "Bash(FOO=1 npm run build:*)"),
    ("env NODE_ENV=test npm run build", "Bash(env NODE_ENV=test npm run build:*)"),
    ("git -C . commit -m x", "Bash(git -C . commit -m x)"),
    ("ls *.txt && make", "Bash(make)"),
    ("git ./x", "Bash(git ./x:*)"),
    ("ssh host ls", "Bash(ssh host ls)"),
    ("uv run pytest", "Bash(uv run pytest)"),
    ("docker exec c ls", "Bash(docker exec c ls)"),
    ("cargo build --release", "Bash(cargo build:*)"),      # 選項在子指令之後：照常給前綴
    ("docker build -t x .", "Bash(docker build:*)"),
    ("npm run format", "Bash(npm run format:*)"),
])
def test_always_prefix_rules_still_offered(cmd, rule):
    e = scoped_engine(WD, "default")
    assert [str(r) for r in e.suggest_rules(BASH, {"command": cmd})] == [rule]


@pytest.mark.parametrize("rule,cmd", [
    ("npm run:*", "npm run start"),
    ("npm run:*", "npm run build 2>&1"),
    ("git commit:*", "git commit -m 'fix tests'"),
    ("pytest:*", "pytest tests/b.py -k x"),
    ("find:*", "find ../up -name y"),
    ("npm run:*", "npm run format"),                    # format 是腳本名稱，不是格式化磁碟
    ("git commit:*", "git commit -m 'fix rm bug'"),     # commit 訊息裡的 rm 是資料
    ("git commit:*", 'git commit -m "del old (a=b) entries"'),
    ("pytest:*", 'pytest -k "a=b"'),
    ("pytest:*", "pytest -vx -rA -n4 --tb=short tests/a.py::test_x[1-2]"),
    ("pytest:*", "pytest -q 2>&1"),
    ("python -m pytest:*", "python -m pytest -k 'not slow' tests"),
    ("go test:*", "go test -run TestX -count=1 -race ./pkg/..."),
    ("go test:*", "go test --timeout=30s ."),
    ("npm test:*", "npm test -- -t 'adds two' --watch=false src/a.test.js"),
    ("npm test:*", "npm test --silent"),
])
def test_prefix_rules_still_cover_ordinary_use(rule, cmd):
    """比對時的檢查不能把正常用法也擋掉。"""
    assert verdict("default", cmd, allow=[f"Bash({rule})"]) == "allow"


def test_edit_allow_rule_does_not_allow_reading_outside(tmp_path):
    """歷史修正 4f3e4e5。"""
    e = scoped_engine(tmp_path, "default", allow=["Edit"])
    args = {"file_path": "out.xlsx", "source": str(tmp_path.parent / "secret.xlsx"), "changes": []}
    assert e.check(T.get("UpdateSpreadsheet"), args).verdict == "ask"


def test_tilde_user_paths_ask():
    """歷史修正 a9ed854。"""
    assert verdict("default", "cat ~root/.ssh/id_rsa") == "ask"


# ---- context/compact ---------------------------------------------------------------------------

def pairs_ok(messages: list[dict]) -> bool:
    pending: set[str] = set()
    for m in messages:
        role = m.get("role")
        if role == "assistant":
            if pending:
                return False
            pending = {c["id"] for c in m.get("tool_calls") or []}
        elif role == "tool":
            if m.get("tool_call_id") not in pending:
                return False
            pending.discard(m["tool_call_id"])
        elif pending:
            return False
    return not pending


def consecutive_users(messages: list[dict]) -> bool:
    return any(a["role"] == "user" and b["role"] == "user" for a, b in zip(messages, messages[1:]))


@st.composite
def histories(draw):
    msgs: list[dict] = []
    n = 0
    for t in range(draw(st.integers(1, 4))):
        msgs.append({"role": "user", "content": f"u{t} " + "q" * draw(st.integers(0, 3000))})
        for _ in range(draw(st.integers(1, 6))):
            ids = [f"c{n + i}" for i in range(draw(st.integers(0, 3)))]
            n += len(ids)
            a = {"role": "assistant", "content": "a" * draw(st.integers(0, 4000))}
            if ids:
                big = draw(st.booleans())
                a["tool_calls"] = [{"id": i, "type": "function", "function": {
                    "name": "Read", "arguments": json.dumps({"x": "z" * 5000}) if big else "{}"}} for i in ids]
            msgs.append(a)
            msgs += [{"role": "tool", "tool_call_id": i, "content": "r" * draw(st.integers(0, 8000))} for i in ids]
    return msgs


class _SummaryModel:
    name = "fake"

    def __init__(self, fail: bool):
        self.fail, self.requests = fail, []

    async def stream(self, messages, tools):
        self.requests.append(messages)
        if self.fail:
            raise RuntimeError("summary failed")
        yield ev.TextDelta(text="SUMMARY")


@settings(max_examples=150, deadline=None, derandomize=True, suppress_health_check=list(HealthCheck))
@given(histories(), st.booleans(), st.sampled_from(["overflow", "manual", None]), st.integers(500, 50_000),
       st.integers(0, 3))
def test_compaction_keeps_a_valid_conversation(msgs, fail, force, summarize_at, keep):
    with tempfile.TemporaryDirectory() as d:
        ctx = make_agent(Path(d), _SummaryModel(fail), compaction=CompactionConfig(clear_at=summarize_at // 2, summarize_at=summarize_at,
                                                       keep_recent_turns=keep), session=Session.create(Path(d), persist=False))
        s = ctx.scope.session
        for m in msgs:
            s.append(m)
        prompt = [m for m in msgs if m["role"] == "user"][-1]["content"]

        async def run():
            return [e async for e in _compact(ctx, _Tokens(), prompt, force_reason=force)]

        asyncio.run(run())
        out = s.messages
        assert out[0]["role"] == "user"
        assert pairs_ok(out)
        assert not consecutive_users(out)
        if force or len(out) < len(msgs):
            assert any(prompt in (m.get("content") or "") for m in out), "目前的請求不見了"
        for req in ctx.scope.model.requests:
            assert pairs_ok([m for m in req if m["role"] != "system"])


@FAST
@given(histories(), st.integers(0, 4), st.integers(0, 60_000))
def test_tail_is_a_proper_suffix_with_intact_pairs(msgs, keep, budget):
    from penna.context.compact import estimate_tokens
    tail = select_recent_tail(msgs, keep, max_tokens=budget)
    if tail:
        assert tail == msgs[len(msgs) - len(tail):] and len(tail) < len(msgs)
        assert tail[0]["role"] != "tool" and pairs_ok([m for m in tail])
        # 模型還沒讀的那一輪（最後一則 assistant 加它的結果）自己放不進預算時，尾段照樣從它開始
        unread_round = msgs[-1]["role"] == "tool" and msgs[len(msgs) - len(tail)]["role"] == "assistant" and \
            all(m["role"] == "tool" for m in tail[1:])
        assert budget <= 0 or estimate_tokens(tail) <= budget or unread_round


@FAST
@given(histories(), st.integers(2_000, 40_000))
def test_shrunk_summary_input_fits_and_keeps_pairs(msgs, budget):
    from penna.context.compact import estimate_tokens
    small = shrink_for_summary(msgs, budget)
    assert small[0]["role"] == "user" and pairs_ok(small) and not consecutive_users(small)
    if small is not msgs:
        assert estimate_tokens(small) <= budget


# ---- task/store --------------------------------------------------------------------------------

OPS = st.lists(st.tuples(st.sampled_from(["A", "B", "lead"]), st.sampled_from(["create", "claim", "update"]),
                         st.integers(1, 4), st.sampled_from([None, "pending", "in_progress", "completed"]),
                         st.sampled_from([None, "A", "B", "lead", ""]), st.lists(st.integers(1, 4), max_size=2)),
               max_size=25)


@settings(max_examples=150, deadline=None, derandomize=True, suppress_health_check=list(HealthCheck))
@given(OPS)
def test_task_store_invariants(ops):
    with tempfile.TemporaryDirectory() as d:
        store = TaskStore.for_workdir(Path(d))
        for agent, op, tid, status, owner, blockers in ops:
            before = {t.id: (t.status, t.owner) for t in store._all()}
            try:
                if op == "create":
                    store.create("t")
                elif op == "claim":
                    store.update(str(tid), agent=agent, status="in_progress")
                else:
                    store.update(str(tid), agent=agent, status=status, owner=owner,
                                 add_blocked_by=[str(b) for b in blockers])
            except TaskError:
                assert {t.id: (t.status, t.owner) for t in store._all()} == before, "被拒絕的更新寫進去了"
                continue
            tasks = {t.id: t for t in store._all()}
            old, now = before.get(str(tid)), tasks.get(str(tid))
            if op != "create" and old and now and old[0] == "in_progress" and old[1] and old[1] != agent \
                    and now.status == "in_progress":
                assert now.owner == old[1], "別人正在做的任務換了持有者"
            for t in tasks.values():
                assert (t.ownerPid != 0) == (t.status == "in_progress")
                assert t.status != "in_progress" or t.owner

            def cyclic(start: str, node: str, seen: frozenset) -> bool:
                return any(b == start or (b in tasks and b not in seen and cyclic(start, b, seen | {b}))
                           for b in tasks[node].blockedBy)
            assert not any(cyclic(t, t, frozenset({t})) for t in tasks), "依賴圖出現循環"


# ---- runtime/trace -----------------------------------------------------------------------------

class _TraceSession:
    def __init__(self, root: Path):
        self.persist, self.id, self.path = True, "run1", root / "run1.jsonl"
        self.workdir, self.traces_root = root, root / "traces"


json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(alphabet=st.characters(codec=None), max_size=20),
    lambda c: st.lists(c, max_size=4) | st.dictionaries(st.text(max_size=5), c, max_size=4), max_leaves=10)


@FAST
@given(json_values)
def test_trace_json_round_trips(obj):
    text = dumps_utf8_safe(obj, default=str)
    text.encode("utf-8")
    assert json.loads(text) == obj


def _seqs(root: Path) -> list[int]:
    out = []
    for line in (root / "events.jsonl").read_bytes().splitlines():
        try:
            out.append(json.loads(line)["seq"])
        except (ValueError, KeyError):
            pass
    return out


@settings(max_examples=40, deadline=None, derandomize=True, suppress_health_check=list(HealthCheck))
@given(st.lists(st.integers(1, 4), min_size=1, max_size=5), st.booleans())
def test_trace_seq_is_strictly_increasing_across_resumes_and_crashes(batches, crash):
    with tempfile.TemporaryDirectory() as d:
        for i, n in enumerate(batches):
            tr._OPEN.clear()
            t = tr.Trace.for_session(_TraceSession(Path(d)))
            for _ in range(n):
                t.record("x", text="é")
            events = t.root / "events.jsonl"
            if crash and i % 2 == 0:
                events.write_bytes(events.read_bytes()[:-5])   # 寫到一半當掉
        tr._OPEN.clear()
        seqs = _seqs(t.root)
        assert seqs == sorted(set(seqs))


def test_two_processes_on_one_trace_never_share_a_seq_or_an_output_file(tmp_path):
    """反例 E：兩個行程接續同一個對話（同一個 trace 目錄）時，序號與工具輸出檔不能撞在一起。"""
    tr._OPEN.clear()
    a = tr.Trace.for_session(_TraceSession(tmp_path))
    tr._OPEN.clear()
    b = tr.Trace.for_session(_TraceSession(tmp_path))
    tr._OPEN.clear()
    paths = []
    for i in range(3):
        a.record("x")
        b.record("y")
        paths.append(a.tool_output(f"a{i}", "Bash", f"from a {i}", agent="lead"))
        paths.append(b.tool_output(f"b{i}", "Bash", f"from b {i}", agent="lead"))
    seqs = _seqs(a.root)
    assert len(seqs) == len(set(seqs)) and seqs == sorted(seqs), seqs
    assert len(set(paths)) == len(paths)
    for i in range(3):
        assert Path(a.output_path("lead", f"a{i}")).read_text(encoding="utf-8") == f"from a {i}"
        assert Path(b.output_path("lead", f"b{i}")).read_text(encoding="utf-8") == f"from b {i}"


def test_in_progress_task_cannot_lose_its_owner(tmp_path):
    """審查找到的反例：持有者帶 owner="" 更新，任務變成「進行中但沒人負責」。"""
    store = TaskStore.for_workdir(tmp_path)
    store.create("t")
    store.update("1", agent="lead", status="in_progress")
    with pytest.raises(TaskError, match="持有者"):
        store.update("1", agent="lead", owner="")
    t = store._read("1")
    assert (t.status, t.owner) == ("in_progress", "lead")
    store.update("1", agent="lead", status="pending", owner="")   # 放回待辦並清掉持有者：可以


@pytest.mark.parametrize("cmd", ["npm run build && cat .env", "npm run build; type .env.local",
                                 "npm run build | grep KEY .env", "npm run build | cat .env"])
def test_allow_rule_does_not_carry_a_secret_env_read(cmd):
    """審查找到的反例：唯讀段不用規則時，npm run:* 曾經順便放行同一個指令裡的 cat .env。"""
    assert verdict("default", cmd, allow=["Bash(npm run:*)"]) == "ask"


@pytest.mark.parametrize("cmd", ["npm run build 2>&1 | tail", "npm run build | head -5"])
def test_allow_rule_covers_a_pipeline_into_read_only_commands(cmd):
    """按了「一律允許」之後，接到 tail、head 的同一類指令不用再問。"""
    assert verdict("default", cmd, allow=["Bash(npm run:*)"]) == "allow"


@pytest.mark.parametrize("cmd", ["ls | $(rm x)", "ls & rm x", "(rm x)", "echo `del x`", "ls & Remove-Item x",
                                 'ls | "rm -rf src"', '"C:/Program Files/Git/usr/bin/rm.exe" x'])
def test_rm_hidden_in_syntax_gets_no_always_rule(cmd):
    """大範圍掃描找到的反例：$( )、`、( )、單獨的 & 裡的 rm 不在開頭，曾經得到「一律允許」的整段規則。"""
    assert scoped_engine(WD, "default").suggest_rules(BASH, {"command": cmd}) == []


# ---- Step 0：決定 1、決定 2(b)、受保護路徑的最後兩個側門 ---------------------------------------------
# 威脅清單寫在測試裡，刻意不 import 產品的表（EXACT_ONLY、TEST_COMMANDS），免得跟著它一起漏。

DESTRUCTIVE = ["git clean", "git rm", "git reset", "git push", "git branch", "terraform apply", "rsync"]
DESTRUCTIVE_WORDS = ["-n", "origin", "main", "src/", "dst/", "--force", "-f", "--hard", "-fdx", "--delete", "-D",
                     "HEAD~1", "-auto-approve", "x", "--cached", "-av", "-a", "plan.out"]


@FAST
@given(st.sampled_from(DESTRUCTIVE), st.lists(st.sampled_from(DESTRUCTIVE_WORDS), max_size=4),
       st.lists(st.sampled_from(DESTRUCTIVE_WORDS), max_size=4), st.sampled_from(["", "FOO=1 ", "/usr/bin/"]))
def test_destructive_subcommands_are_remembered_only_as_typed(head, shown_words, later_words, lead):
    """決定 2(b)：git push、git clean、rsync 這類指令按了「一律允許」之後，只有一字不差的同一個指令不再問。"""
    shown = " ".join([lead + head, *shown_words])
    later = " ".join([lead + head, *later_words])
    rules = [str(r) for r in scoped_engine(WD, "default").remember(BASH, {"command": shown})]
    assume(rules)
    before = verdict("default", later)
    after = verdict("default", later, allow=rules)
    if after == "allow" and before != "allow":
        assert later == shown, (shown, rules, later)


TESTERS = {
    "pytest": {"--basetemp", "-p", "-c", "--config-file", "--rootdir", "-o", "--override-ini", "--confcutdir",
               "--pastebin", "--junitxml", "--junit-xml", "--pdbcls", "--debug"},
    "python -m pytest": {"--basetemp", "-p", "-c", "--rootdir", "-o", "--confcutdir", "--pastebin", "--junitxml"},
    "go test": {"-exec", "--exec", "-toolexec", "-o", "-overlay", "-modfile", "-coverprofile", "-args"},
    "npm test": {"--prefix", "-C", "-w", "--workspace", "--workspaces", "--script-shell", "--userconfig"},
}
OUTSIDE = {"/etc", "../up", "~", "C:/x", "$HOME", ".*", "tests/../../x"}
GO_REMOTE = "github.com/x/y"   # 只有 go test 會把它當成網路上的模組下載執行；其他指令眼中它是工作資料夾內的路徑
TEST_WORDS = ["-q", "-x", "-v", "-k", "a", "tests/a.py", "./...", "./pkg", "-run", "TestX", "-count=1", "--",
              "--basetemp=src", "--basetemp", "src", "-p", "evil", "-c", "x.ini", "--rootdir=/", "-o", "cache_dir=/",
              "--pastebin=all", "--junitxml=out.xml", "-exec", "rm", "-toolexec", "-args", "--prefix", "-w",
              "--script-shell=sh", "--config=/etc/x", "--silent", GO_REMOTE, *sorted(OUTSIDE)]


# 值不是路徑的選項：-k 是關鍵字表達式、-run 是名稱的正規式、go test -p 是平行數。它們的值寫成 $HOME 也碰不到檔案。
NOT_A_PATH = {"pytest": {"-k"}, "python -m pytest": {"-k"}, "go test": {"-run", "-p"}, "npm test": set()}


def _danger(tester: str, words: list[str]) -> Counter:
    """會刪資料、執行別的程式或碰到工作資料夾外的詞。-- 之後的詞是位置參數（pytest 當成路徑、npm test 交給
    專案的測試腳本），所以選項只算 -- 之前的；工作資料夾外的路徑（含 --x=/etc 的值）除了上面那些選項的值，哪裡都算。"""
    cut = words.index("--") if "--" in words and tester != "go test" else len(words)   # go 的 -- 沒驗證過：全算
    found = Counter()
    for i, w in enumerate(words):
        is_value = 0 < i < cut and words[i - 1] in NOT_A_PATH[tester]
        if (i < cut and w.split("=")[0] in TESTERS[tester]) or (not is_value and (
                w in OUTSIDE or (w == GO_REMOTE and tester == "go test")
                or any(v in OUTSIDE or v.startswith("/") for v in w.split("=")[1:]))):
            found[w] += 1
    return found


@FAST
@given(st.sampled_from(sorted(TESTERS)), st.lists(st.sampled_from(TEST_WORDS), max_size=4),
       st.lists(st.sampled_from(TEST_WORDS), max_size=4))
def test_test_command_rules_never_unlock_deleting_or_outside_options(tester, shown_words, later_words):
    """決定 1：pytest:*、go test:*、npm test:* 只放行一般的測試用法。--basetemp（先清空目錄）、-p、-exec、-toolexec 與
    npm test --prefix／-w（換成別的 package.json）與工作資料夾外的路徑，使用者沒看過就不放行。"""
    shown, later = " ".join([tester, *shown_words]), " ".join([tester, *later_words])
    rules = [str(r) for r in scoped_engine(WD, "default").remember(BASH, {"command": shown})]
    assume(rules)
    before = verdict("default", later)
    after = verdict("default", later, allow=rules)
    if after == "allow" and before != "allow":
        assert not (_danger(tester, later_words) - _danger(tester, shown_words)), (shown, rules, later)


class _SpyClassifier:
    def __init__(self):
        self.calls = 0

    async def classify(self, tool, args, context):
        self.calls += 1
        return "allow", "spy"


@pytest.fixture
def fake_home(tmp_path, monkeypatch) -> Path:
    home = (tmp_path / "home").resolve()
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    assert Path.home().resolve() == home
    return home


def _never_auto(tool_name: str, args: dict, workdir: Path, modes=("default", "acceptEdits", "auto")) -> None:
    """P5 的三個條件分開驗：判定不是 allow；按了「一律允許」之後仍然問；auto 模式不交給分類器。"""
    tool = T.get(tool_name)
    for mode in modes:
        e = scoped_engine(workdir, mode)
        assert e.check(tool, args).verdict != "allow", (mode, args)
        assert e.suggest_rules(tool, args) == [], (mode, args)
        e.remember(tool, args)
        assert e.check(tool, args).verdict != "allow", (mode, args, e.session_allow)
        spy = _SpyClassifier()
        e = scoped_engine(workdir, mode)
        e.engine.classifier = spy
        assert asyncio.run(e.check_async(tool, args, [])).verdict != "allow", (mode, args)
        assert spy.calls == 0, (mode, args)


HOME_AGENT = ["~/.penna/memory/x.md", "~/.penna/memory/MEMORY.md", "~/.PENNA/memory/x.md", "~/.penna./settings.json",
              "~/.penna/settings.local.json", "~/.penna/skills/x/SKILL.md", "~/.penna/AGENTS.md", "{home}/.penna/memory/x.md",
              "{home}\\.penna\\memory\\x.md", "~/.penna/memory/x.md:stream"]


@pytest.mark.parametrize("path", HOME_AGENT)
@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_user_level_agent_files_are_never_auto_allowed(fake_home, tmp_path, path, tool):
    """~/.penna/ 在工作資料夾外：以前 auto 模式會交給分類器，/allow Edit 也會放行，繞過使用者層級的設定保護。"""
    work = tmp_path / "work"
    work.mkdir()
    args = {"file_path": path.format(home=fake_home), "content": "x", "old_string": "a", "new_string": "b"}
    _never_auto(tool, args, work)
    e = scoped_engine(work, "default", allow=["Edit(~/notes/**)"])
    e.engine.session_allow.append(parse_rule("Edit"))   # 本次對話記住的沒範圍 Edit 規則也不涵蓋
    assert e.check(T.get(tool), args).verdict == "ask"


BASH_WRITES = ["cp a.txt {}", "sed -i s/a/b/ {}", "tee -a {}", "Set-Content -Path {} -Value x",
               "python tools/w.py --out={}", "mv a.txt {}", "echo x >> {}"]
BASH_TARGETS = ["~/.penna/memory/x.md", "$HOME/.penna/memory/MEMORY.md", "${HOME}/.penna/settings.json",
                "%USERPROFILE%\\.penna\\settings.json", "$env:USERPROFILE\\.penna\\memory\\x.md", "{home}/.penna/memory/x.md",
                ".penna/settings.local.json", ".penna/settings.json", ".PENNA./memory/x.md", '.pe"nna"/memory/x.md',
                ".pe*/settings.json", ".penna/trust.json", ".git/hooks/pre-commit", "sub/AGENTS.md", ".penna"]


@pytest.mark.parametrize("target", BASH_TARGETS)
@pytest.mark.parametrize("write", BASH_WRITES)
def test_bash_writes_to_protected_paths_are_never_auto_allowed(fake_home, tmp_path, write, target):
    """同一個側門的 Bash 版：cp、sed -i、tee、Set-Content 寫進受保護的路徑，以前會拿到整段原文的「一律允許」，
    auto 模式也會交給分類器。"""
    work = tmp_path / "work"
    work.mkdir()
    _never_auto("Bash", {"command": write.replace("{}", target.replace("{home}", str(fake_home)))}, work)


@pytest.mark.parametrize("tool,args", [
    ("Read", {"file_path": ".penna/settings.local.json"}),
    ("Read", {"file_path": ".PENNA/Settings.Local.Json."}),
    ("Read", {"file_path": "~/.penna/settings.local.json"}),
    ("Bash", {"command": "cat .penna/settings.local.json"}),
    ("Bash", {"command": "type .penna\\settings.local.json"}),
    ("Bash", {"command": "Get-Content -Path:.penna/settings.local.json"}),
    ("Bash", {"command": 'cat .pe"nna"/settings.local.json'}),
    ("Bash", {"command": "git show HEAD:.penna/settings.local.json"}),
    ("Write", {"file_path": ".penna/settings.local.json", "content": "{}"}),
    ("Edit", {"file_path": ".penna/settings.local.json", "old_string": "a", "new_string": "b"}),
    ("Write", {"file_path": ".PENNA/Settings.Local.Json.", "content": "{}"}),
])
def test_reading_or_writing_the_endpoint_key_file_always_asks(fake_home, tmp_path, tool, args):
    """/config api_key 把金鑰寫進 .penna/settings.local.json：讀它和讀 .env 一樣每次都問（含 auto 模式），
    寫它也一樣。"""
    work = tmp_path / "work"
    (work / ".penna").mkdir(parents=True)
    _never_auto(tool, args, work)


@pytest.mark.parametrize("cmd", ["ls .penna", "cat .penna/settings.json", "git status", "cat .gitignore"])
def test_reading_ordinary_agent_files_is_still_allowed(tmp_path, cmd):
    assert scoped_engine(tmp_path, "default").check(BASH, {"command": cmd}).verdict == "allow"


@pytest.mark.parametrize("cmd,rule", [
    ("python .penna/skills/verify-penna/scripts/verify_penna.py",
     "Bash(python .penna/skills/verify-penna/scripts/verify_penna.py:*)"),   # skill 附帶的腳本照常給規則
    ("cp a.txt .penna/worktrees/task-1/a.txt", "Bash(cp a.txt .penna/worktrees/task-1/a.txt:*)"),
    ("cp a.txt .pennant/x", "Bash(cp a.txt .pennant/x:*)"),
])
def test_ordinary_agent_paths_still_get_always_rules(tmp_path, cmd, rule):
    assert [str(r) for r in scoped_engine(tmp_path, "default").suggest_rules(BASH, {"command": cmd})] == [rule]


# 獨立審查（Step 0）找到的反例：.. 路徑段、shell 展開、金鑰檔的萬用字元與 cd、commit 訊息誤判
@pytest.mark.parametrize("cmd", [
    "cp a.txt .penna/worktrees/../x", "tee .penna/plans/../settings.json", "cp a.txt .penna/./settings.json",
    "cp a.txt .pen{n,}a/x", "tee {.penna,x}/x", r"cp a.txt .pe\nna/x", "cp a.txt .pen$X/x", "cp a.txt .pe${X}nna/x",
    "cp a.txt ${X:-.penna}/x", "cp a.txt .penna{,}/x", "cp a.txt ~/.penna{,}/x", "cp a.txt $HOME/.pen{n,}a/x",
    "cp a.txt .pe`echo`nna/x", "cp a.txt .g{i,}t/hooks/pre-commit", "echo x 2>.git/hooks/a",
])
def test_review_bash_spellings_of_protected_paths(fake_home, tmp_path, cmd):
    work = tmp_path / "work"
    work.mkdir()
    _never_auto("Bash", {"command": cmd}, work)


@pytest.mark.parametrize("cmd", [
    "cat .penna/settings.loc*", "cat .penna/s*", "cat .penna/*", "cat .penna/*.json", "cat .penna/./settings.local.json",
    "cat .penna/worktrees/../settings.local.json", "cd .penna && cat settings.local.json",
    "cd .penna; cat settings.local.json", "pushd .penna && type settings.local.json", r"cat .penna/settings.local.js\on",
    "cat .penna/settings.local.json::$DATA",
])
def test_review_key_file_reads_always_ask(fake_home, tmp_path, cmd):
    work = tmp_path / "work"
    (work / ".penna").mkdir(parents=True)
    _never_auto("Bash", {"command": cmd}, work)


@pytest.mark.parametrize("cmd,rule", [
    ("git commit -m 'update AGENTS.md'", "Bash(git commit:*)"),
    ("git commit -m 'fix .env handling'", "Bash(git commit:*)"),
    ("git commit -m 'a, b=.git'", "Bash(git commit:*)"),
    ('git commit -m "touch .penna docs"', "Bash(git commit:*)"),
])
def test_review_commit_messages_are_not_path_mentions(tmp_path, cmd, rule):
    assert [str(r) for r in scoped_engine(tmp_path, "default").suggest_rules(BASH, {"command": cmd})] == [rule]


@pytest.mark.parametrize("shown,later", [
    ("pytest -k a", "pytest .* -q"),
    ("pytest -k a", "pytest @args.txt"),
])
def test_review_test_command_counterexamples(shown, later):
    e = scoped_engine(WD, "default")
    e.remember(BASH, {"command": shown})
    assert e.check(BASH, {"command": later}).verdict != "allow", e.session_allow


def test_review_go_test_parallel_option_is_ordinary():
    assert verdict("default", "go test -count=1 -p 4 ./pkg", allow=["Bash(go test:*)"]) == "allow"
