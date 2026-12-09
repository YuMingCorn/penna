"""確定性核心的不變量：permission、context/compact、task/store、runtime/trace。

每條不變量都用 hypothesis 產生邊界輸入去打；紅隊找到的反例（A～F）與歷史修過的 bug 另外寫成固定案例，
之後改壞了會直接指出是哪一個。只測本機邏輯，不呼叫任何模型 API。
"""

from __future__ import annotations

import json
import tempfile
from collections import Counter
from pathlib import Path

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from penna.permission.bash_policy import NEVER_ALWAYS
from penna.tools import default_tools
from .agent_factory import scoped_engine

T = default_tools()
BASH = T.get("Bash")
WD = Path(tempfile.mkdtemp()).resolve()
# derandomize：每次跑同一批例子，失敗一定能重現（使用者要求可重複的測試）
FAST = settings(max_examples=300, deadline=None, derandomize=True, suppress_health_check=list(HealthCheck))

# ---- 產生 shell 指令 -----------------------------------------------------------------------


def verdict(mode: str, cmd: str, **rules) -> str:
    return scoped_engine(WD, mode, **rules).check(BASH, {"command": cmd}).verdict


# 測試自己的威脅模型（刻意不 import 產品的清單，免得跟著它一起漏）：這些程式會把後面的詞當成指令執行。


# ---- permission ----------------------------------------------------------------------------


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


# ---- context/compact ---------------------------------------------------------------------------


# ---- task/store --------------------------------------------------------------------------------


# ---- runtime/trace -----------------------------------------------------------------------------


@pytest.mark.parametrize("cmd", ["ls | $(rm x)", "ls & rm x", "(rm x)", "echo `del x`", "ls & Remove-Item x",
                                 'ls | "rm -rf src"', '"C:/Program Files/Git/usr/bin/rm.exe" x'])
def test_rm_hidden_in_syntax_gets_no_always_rule(cmd):
    """大範圍掃描找到的反例：$( )、`、( )、單獨的 & 裡的 rm 不在開頭，曾經得到「一律允許」的整段規則。"""
    assert scoped_engine(WD, "default").suggest_rules(BASH, {"command": cmd}) == []


# ---- Step 0：決定 1、決定 2(b)、受保護路徑的最後兩個側門 ---------------------------------------------
# 威脅清單寫在測試裡，刻意不 import 產品的表（EXACT_ONLY、TEST_COMMANDS），免得跟著它一起漏。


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


# 獨立審查（Step 0）找到的反例：.. 路徑段、shell 展開、金鑰檔的萬用字元與 cd、commit 訊息誤判


