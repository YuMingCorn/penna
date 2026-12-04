"""verify-giga（.agent/skills/verify-giga）的 --out 檔案鎖與 compare 子指令的離線測試。

兩個「版本」各用假模型伺服器（vg_stub）真的跑一次 `eval --stub`（第二個版本是加了一行註解的原始碼副本，
所以 harness_source_sha 真的不同），再用 compare 比；邊界情況（三個以上的輸出、沒有 trace 的舊輸出、
只在一邊出現的題目）從那份真實的紀錄複製修改，再交給真正的 write_results 寫出，免得測試用的紀錄形狀和實際脫節。
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
VG_DIR = ROOT / ".agent" / "skills" / "verify-giga" / "scripts"
HEX12 = re.compile(r"[0-9a-f]{12}")


def _load_vg():
    spec = importlib.util.spec_from_file_location("verify_giga", VG_DIR / "verify_giga.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["verify_giga"] = mod
    spec.loader.exec_module(mod)          # 它自己把 scripts/ 放進 sys.path，之後 vg_core 就在 sys.modules 裡
    return mod, sys.modules["vg_core"]


def _eval_args(out: Path, *extra: str) -> list[str]:
    return ["eval", "--stub", "--tasks", "single_file_edit", "--trials", "1", "--python", sys.executable,
            "--out", str(out), *extra]


@pytest.fixture(scope="module")
def two_versions(tmp_path_factory):
    """版本 A：目前的原始碼，stub 腳本走對的路。版本 B：原始碼副本多一行註解（sha 不同），stub 腳本走錯的路。"""
    base = tmp_path_factory.mktemp("two_versions")
    frozen = base / "frozen_b" / "agent_harness"
    shutil.copytree(ROOT / "agent_harness", frozen,
                    ignore=shutil.ignore_patterns("tests", "__pycache__", ".pytest_cache", "*.pyc"))
    with (frozen / "__init__.py").open("a", encoding="utf-8") as f:
        f.write("\n# version B\n")
    vg, core = _load_vg()
    a, b = base / "out_a", base / "out_b"
    assert vg.main(_eval_args(a)) == 0
    assert vg.main(_eval_args(b, "--stub-variant", "single_file_edit=fail", "--giga-src", str(frozen))) == 0
    load = lambda p: json.loads((p / "results.json").read_text(encoding="utf-8"))  # noqa: E731
    return {"vg": vg, "core": core, "a": a, "b": b, "ra": load(a), "rb": load(b), "base": base}


# ---- --out 檔案鎖 ---------------------------------------------------------------------------------------------

def test_a_second_run_on_the_same_out_is_refused_before_it_touches_anything(tmp_path: Path, capsys):
    vg, core = _load_vg()
    out = tmp_path / "out"
    with core.out_dir_lock(out):
        code = vg.main(_eval_args(out))
    err = capsys.readouterr().err
    assert code == 4 and "in use by another verify_giga run" in err and str(os.getpid()) in err
    assert not (out / "doctor.json").exists() and not (out / "results.json").exists()   # 連醫生檢查都沒跑
    with core.out_dir_lock(out):          # 放掉之後同一個 out 又能用
        pass


def test_the_lock_dies_with_its_holder(tmp_path: Path):
    import signal

    _, core = _load_vg()
    out = tmp_path / "out"
    holder_code = """
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import vg_core
with vg_core.out_dir_lock(Path(sys.argv[2])):
    print('held', os.getpid(), flush=True)
    time.sleep(60)
"""
    holder =subprocess.Popen([sys.executable, "-c", holder_code, str(VG_DIR), str(out)], stdout=subprocess.PIPE, text=True)
    real_pid = 0
    try:
        word, pid = holder.stdout.readline().split()
        real_pid = int(pid)           # Windows 的 venv python 是轉接程式，Popen.pid 不是真正持鎖的那個行程
        assert word == "held"
        with pytest.raises(core.OutDirBusy) as exc:
            with core.out_dir_lock(out):
                pass
        assert str(real_pid) in str(exc.value)                 # 訊息說得出是誰占著
    finally:
        if real_pid:
            try:
                os.kill(real_pid, signal.SIGTERM)
            except OSError:
                pass
        holder.kill()
        holder.wait()
    for _ in range(50):                    # 持有者被殺掉，作業系統放掉鎖：不會留下卡死的鎖
        try:
            with core.out_dir_lock(out):
                break
        except core.OutDirBusy:
            import time
            time.sleep(0.1)
    else:
        pytest.fail("the lock was still held after its holder was killed")


def test_drive_and_doctor_also_refuse_a_busy_out(tmp_path: Path, capsys):
    vg, core = _load_vg()
    out = tmp_path / "out"
    with core.out_dir_lock(out):
        assert vg.main(["doctor", "--stub", "--out", str(out)]) == 4
        assert vg.main(["drive", "--stub-script", str(VG_DIR / "examples" / "write_hello.stub.json"),
                        "--prompt", "x", "--expect", "hello.txt=hello", "--out", str(out)]) == 4
    assert not (out / "doctor.json").exists()


# ---- 執行紀錄寫下 compare 需要的東西 ---------------------------------------------------------------------------

def test_a_real_run_records_sha_model_guards_tokens_and_a_trace_copy(two_versions):
    ra, rb = two_versions["ra"], two_versions["rb"]
    for doc in (ra, rb):
        rec = doc["runs"][0]
        trace = rec["trace"]
        assert HEX12.fullmatch(trace["harness_source_sha"]) and trace["model"] == "stub"
        assert isinstance(trace["guards"], dict) and trace["guards"]      # 鍵名由 harness 決定，這裡不寫死
        assert trace["model_calls"] >= 1 and trace["prompt_tokens"] > 0
        assert (doc["header"]["harness_source_sha"], doc["header"]["model"]) == (trace["harness_source_sha"], "stub")
        assert doc["header"]["guards"] == trace["guards"]
    assert ra["runs"][0]["trace"]["harness_source_sha"] != rb["runs"][0]["trace"]["harness_source_sha"]
    copied = Path(ra["runs"][0]["evidence_dir"]) / "traces"
    (run_dir,) = [d for d in copied.iterdir() if d.is_dir()]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["harness_source_sha"] == ra["runs"][0]["trace"]["harness_source_sha"]
    rows = [json.loads(line) for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    lead_guards = next(r["guards"] for r in rows if r.get("type") == "request" and r.get("agent") == "lead")
    assert ra["runs"][0]["trace"]["guards"] == lead_guards == ra["header"]["guards"]   # 以 lead 的 request 紀錄為準


# ---- compare ---------------------------------------------------------------------------------------------------

def test_compare_of_two_real_runs_prints_the_per_task_differences(two_versions, capsys, tmp_path: Path):
    vg, a, b = two_versions["vg"], two_versions["a"], two_versions["b"]
    capsys.readouterr()
    jpath = tmp_path / "cmp.json"
    assert vg.main(["compare", str(a), str(b), "--json-out", str(jpath)]) == 0
    table = capsys.readouterr().out
    cmp = json.loads(jpath.read_text(encoding="utf-8"))
    run_a, run_b = cmp["runs"]
    assert (run_a["label"], run_b["label"], cmp["baseline"]) == ("A", "B", "A")
    assert HEX12.fullmatch(run_a["harness_source_sha"]) and run_a["harness_source_sha"] != run_b["harness_source_sha"]
    assert run_a["model"] == run_b["model"] == "stub"
    for run in (run_a, run_b):                                     # 標籤三項都印出來
        assert f"sha={run['harness_source_sha']}" in table and "model=stub" in table
    first_key = next(iter(run_a["guards"]))                        # 不寫死鍵名：harness 之後會新增
    assert f"guards={first_key}=" in table
    (task,) = cmp["tasks"]
    assert task["task"] == "single_file_edit" and task["changed"]
    assert (task["by_run"]["A"]["outcome"], task["by_run"]["B"]["outcome"]) == ("PASS", "FAIL")
    assert task["diff"]["B"]["outcome"] == "PASS->FAIL" and "A" not in task["diff"]
    assert isinstance(task["diff"]["B"]["tokens"], int) and isinstance(task["diff"]["B"]["seconds"], float)
    row = next(line for line in table.splitlines() if line.startswith("single_file_edit"))
    assert "PASS" in row and "FAIL" in row and "PASS->FAIL" in row
    assert run_a["tokens_source"] == run_b["tokens_source"] == "trace"
    assert (run_a["totals"]["pass"], run_b["totals"]["pass"]) == (1, 0)


def _write_output(vg, out: Path, header: dict, runs: list[dict]) -> Path:
    out.mkdir(parents=True)
    vg.write_results(out, header, runs)         # 真正的寫入程式，不是手寫的 JSON
    return out


def _derive(template: dict, task: str, status: str, tokens: int, seconds: float, *, trial: int = 1,
            sha: str | None = None, model: str | None = None, guards: dict | None = None, trace: bool = True) -> dict:
    rec = copy.deepcopy(template)
    rec.update(task=task, status=status, trial=trial)
    rec["metrics"].update(prompt_tokens=tokens - 10, completion_tokens=10, wall_seconds=seconds)
    if trace:
        rec["trace"].update(prompt_tokens=tokens - 10, completion_tokens=10, model_calls=2)
        for key, value in (("harness_source_sha", sha), ("model", model), ("guards", guards)):
            if value is not None:
                rec["trace"][key] = value
    else:
        rec.pop("trace")
    return rec


def test_compare_handles_three_outputs_missing_tasks_invalid_runs_and_old_outputs_without_a_trace(two_versions, capsys, tmp_path: Path):
    vg = two_versions["vg"]
    template = two_versions["ra"]["runs"][0]
    header = two_versions["ra"]["header"]
    on = {"repetition_guard": True, "task_reminder": True}
    off = {"repetition_guard": False, "task_reminder": False}
    x = _write_output(vg, tmp_path / "x", header, [
        _derive(template, "t1", "pass", 1000, 2.0, sha="a" * 12, model="m1", guards=on),
        _derive(template, "t2", "fail", 2000, 4.0, sha="a" * 12, model="m1", guards=on)])
    y = _write_output(vg, tmp_path / "y", header, [
        _derive(template, "t1", "fail", 1500, 3.0, sha="b" * 12, model="m2", guards=off),
        _derive(template, "t3", "pass", 700, 1.0, sha="b" * 12, model="m2", guards=off)])
    old_header = {k: v for k, v in header.items() if k not in ("harness_source_sha", "model", "guards")}
    z = _write_output(vg, tmp_path / "z", old_header, [      # 沒有 trace 的舊輸出：標籤是空的，tokens 改用對話存檔的用量
        _derive(template, "t1", "pass", 1200, 2.5, trace=False),
        _derive(template, "t1", "invalid", 5, 0.1, trial=2, trace=False)])
    capsys.readouterr()
    jpath = tmp_path / "cmp.json"
    assert vg.main(["compare", str(x), str(y), str(z), "--json-out", str(jpath)]) == 0
    table = capsys.readouterr().out
    cmp = json.loads(jpath.read_text(encoding="utf-8"))
    rx, ry, rz = cmp["runs"]
    assert (rx["label"], ry["label"], rz["label"], cmp["baseline"]) == ("A", "B", "C", "A")
    assert (rx["model"], ry["model"], rz["model"]) == ("m1", "m2", "")
    assert (rx["guards"], ry["guards"], rz["guards"]) == (on, off, {})      # 沒記錄 guards 的一律是空的
    assert re.search(r"^\s*C\s+sha=-\s+model=-\s+guards=-", table, re.M)           # 空的標籤印成 -
    tasks = {t["task"]: t for t in cmp["tasks"]}
    assert set(tasks) == {"t1", "t2", "t3"}
    t1 = tasks["t1"]
    assert t1["diff"]["B"] == {"outcome": "PASS->FAIL", "tokens": 500, "tokens_pct": 50.0, "seconds": 1.0}
    assert t1["by_run"]["C"]["outcome"] == "PASS" and t1["by_run"]["C"]["invalid"] == 1   # invalid 不算進通過與否
    assert (t1["by_run"]["C"]["trials"], t1["by_run"]["C"]["valid"], t1["by_run"]["C"]["pass"]) == (2, 1, 1)
    assert t1["by_run"]["C"]["tokens"] == 1200                                          # 只算有效的那次
    assert tasks["t2"]["by_run"]["B"] is None and tasks["t2"]["diff"]["B"]["outcome"] is None   # 只在一邊：是空缺，不是 0
    assert tasks["t3"]["by_run"]["A"] is None and tasks["t3"]["by_run"]["B"]["outcome"] == "PASS"
    assert tasks["t3"]["changed"] and tasks["t2"]["changed"]
    assert (rx["tokens_source"], rz["tokens_source"]) == ("trace", "session")
    assert any("tokens" in w and "not comparable" in w for w in cmp["warnings"])     # 兩種用量來源混比要警告
    assert "not comparable" in table


def test_compare_warns_when_one_output_mixes_source_trees_and_refuses_a_missing_output(two_versions, capsys, tmp_path: Path):
    vg = two_versions["vg"]
    template, header = two_versions["ra"]["runs"][0], two_versions["ra"]["header"]
    mixed = _write_output(vg, tmp_path / "mixed", header, [
        _derive(template, "t1", "pass", 1000, 2.0, sha="a" * 12, model="m1"),
        _derive(template, "t2", "pass", 1000, 2.0, sha="b" * 12, model="m1")])
    other = _write_output(vg, tmp_path / "other", header, [_derive(template, "t1", "pass", 900, 2.0, sha="c" * 12, model="m1")])
    capsys.readouterr()
    jpath = tmp_path / "cmp.json"
    assert vg.main(["compare", str(mixed), str(other), "--json-out", str(jpath)]) == 0
    cmp = json.loads(jpath.read_text(encoding="utf-8"))
    assert cmp["runs"][0]["harness_source_sha"] == "a" * 12 + "," + "b" * 12      # 全列出，不挑一個
    assert any("more than one source" in w for w in cmp["warnings"])
    assert vg.main(["compare", str(mixed), str(tmp_path / "nope")]) == 2
    assert "nope" in capsys.readouterr().err
    with pytest.raises(SystemExit):        # 至少兩個輸出
        vg.main(["compare", str(mixed)])


def test_compare_shows_guard_differences_key_by_key_and_treats_the_keys_as_opaque(two_versions, capsys, tmp_path: Path):
    """guards 是不透明的字典：compare 不認得任何鍵名，之後 harness 新增鍵（例如視窗比例的門檻）不用改 compare。"""
    vg = two_versions["vg"]
    template, header = two_versions["ra"]["runs"][0], two_versions["ra"]["header"]
    base = {"inline_tool_calls": True, "edit_reindent": True, "compact_clear_tokens": 16000, "shared_key": "same"}
    other = {"inline_tool_calls": False, "edit_reindent": True, "compact_clear_tokens": 24000, "shared_key": "same",
             "key_only_in_b": "x"}
    a = _write_output(vg, tmp_path / "a", header, [_derive(template, "t1", "pass", 1000, 2.0, sha="a" * 12, model="m", guards=base)])
    b = _write_output(vg, tmp_path / "b", header, [_derive(template, "t1", "pass", 1000, 2.0, sha="b" * 12, model="m", guards=other)])
    c = _write_output(vg, tmp_path / "c", header, [_derive(template, "t1", "pass", 1000, 2.0, sha="c" * 12, model="m", guards=base)])
    capsys.readouterr()
    jpath = tmp_path / "cmp.json"
    assert vg.main(["compare", str(a), str(b), str(c), "--json-out", str(jpath)]) == 0
    table = capsys.readouterr().out
    cmp = json.loads(jpath.read_text(encoding="utf-8"))
    diff = {row["key"]: row["values"] for row in cmp["guards_diff"]}
    assert diff == {"inline_tool_calls": {"A": True, "B": False, "C": True},
                    "compact_clear_tokens": {"A": 16000, "B": 24000, "C": 16000},
                    "key_only_in_b": {"A": None, "B": "x", "C": None}}       # 沒記錄的是 null，和 false 分得開
    assert [row["key"] for row in cmp["guards_diff"]] == sorted(diff)         # 鍵名排序，輸出穩定
    section = table.split("Guards that differ")[1].split("\n\n")[0]
    assert re.search(r"inline_tool_calls\s+A=on\s+B=off\s+C=on", section)
    assert re.search(r"compact_clear_tokens\s+A=16000\s+B=24000\s+C=16000", section)
    assert re.search(r"key_only_in_b\s+A=n/a\s+B=x\s+C=n/a", section)
    assert "edit_reindent" not in section and "shared_key" not in section     # 一樣的鍵不列

    same = _write_output(vg, tmp_path / "same", header, [_derive(template, "t1", "pass", 1000, 2.0, sha="d" * 12, model="m", guards=base)])
    capsys.readouterr()
    assert vg.main(["compare", str(a), str(same), "--json-out", str(tmp_path / "cmp2.json")]) == 0
    assert "Guards that differ: none" in capsys.readouterr().out
    assert json.loads((tmp_path / "cmp2.json").read_text(encoding="utf-8"))["guards_diff"] == []


def test_trace_summary_reads_the_guards_from_the_lead_request_records(tmp_path: Path):
    """guards 以 trace 的 request 紀錄為準（沒有就是空的）；其他代理人的 request 不算。"""
    _vg, vg = _load_vg()          # vg_core

    def trace(name: str, rows: list[dict], manifest: dict | None = None) -> Path:
        d = tmp_path / name / "run-1"
        d.mkdir(parents=True)
        (d / "manifest.json").write_text(json.dumps({"harness_source_sha": "e" * 12, **(manifest or {})}), encoding="utf-8")
        (d / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return tmp_path / name

    keys = {"inline_tool_calls": True, "edit_reindent": False, "memory_select": True, "compact_clear_tokens": 16000,
            "compact_summary_tokens": 40000, "repetition_guard": True, "task_reminder": False}
    sub = {"type": "request", "agent": "explore", "model": "m", "guards": {"only_the_sub_agent": 1}}
    lead = {"type": "request", "agent": "lead", "model": "m", "guards": keys}
    got = vg.trace_summary(trace("with", [sub, lead]))
    assert got["guards"] == keys and got["model"] == "m"
    assert vg.trace_summary(trace("without", [{"type": "request", "agent": "lead", "model": "m"}]))["guards"] == {}
    assert vg.trace_summary(tmp_path / "no-such-folder")["guards"] == {}
    both = vg.trace_summary(trace("both", [lead], manifest={"guards": {"stale": 1}}))
    assert both["guards"] == keys


def test_the_total_row_shows_a_dash_not_zero_when_an_output_has_no_tokens_or_seconds(two_versions, capsys, tmp_path: Path):
    vg = two_versions["vg"]
    template, header = two_versions["ra"]["runs"][0], two_versions["ra"]["header"]

    def bare(task: str, status: str) -> dict:
        rec = _derive(template, task, status, 1000, 2.0, trace=False)
        for key in ("prompt_tokens", "completion_tokens", "wall_seconds"):
            rec["metrics"].pop(key, None)
        return rec

    a = _write_output(vg, tmp_path / "a", header, [bare("t1", "pass")])
    b = _write_output(vg, tmp_path / "b", header, [_derive(template, "t1", "pass", 900, 1.5, sha="b" * 12, model="m")])
    capsys.readouterr()
    jpath = tmp_path / "cmp.json"
    assert vg.main(["compare", str(a), str(b), "--json-out", str(jpath)]) == 0
    table = capsys.readouterr().out
    cmp = json.loads(jpath.read_text(encoding="utf-8"))
    ta, tb = cmp["runs"][0]["totals"], cmp["runs"][1]["totals"]
    assert (ta["tokens"], ta["seconds"]) == (None, None)             # 沒有數字就是空缺，不是 0
    assert (tb["tokens"], tb["seconds"]) == (900, 1.5)
    total_row = next(line for line in table.splitlines() if line.startswith("TOTAL"))
    assert "+0 tok" not in total_row and "+0.0 s" not in total_row and "-900" not in total_row   # 空缺不能算成差異
    assert re.search(r"TOTAL\s+1/1 pass\s+-\s+-\s+1/1 pass\s+900\s+1\.5\s+\+0 pass", total_row)


def test_two_outputs_that_each_mix_token_sources_still_get_the_not_comparable_warning(two_versions, capsys, tmp_path: Path):
    vg = two_versions["vg"]
    template, header = two_versions["ra"]["runs"][0], two_versions["ra"]["header"]

    def mixed(name: str) -> Path:
        return _write_output(vg, tmp_path / name, header, [
            _derive(template, "t1", "pass", 1000, 2.0, sha="a" * 12, model="m"),
            _derive(template, "t2", "pass", 1000, 2.0, trace=False)])

    a, b = mixed("a"), mixed("b")
    capsys.readouterr()
    jpath = tmp_path / "cmp.json"
    assert vg.main(["compare", str(a), str(b), "--json-out", str(jpath)]) == 0
    cmp = json.loads(jpath.read_text(encoding="utf-8"))
    assert [r["tokens_source"] for r in cmp["runs"]] == ["mixed", "mixed"]
    assert any("tokens are not comparable" in w for w in cmp["warnings"])


def test_jdump_never_aborts_the_writer_when_a_reader_blocks_the_atomic_replace(tmp_path: Path, monkeypatch):
    """Windows：讀取端開著 results.json（沒有 delete 共享）時 os.replace 會丟 PermissionError；寫入端是跑很久的 eval，不能因此中斷。"""
    vg, _core = _load_vg()
    monkeypatch.setattr(vg.time, "sleep", lambda _s: None)
    real_replace = os.replace
    target = tmp_path / "results.json"
    target.write_text('{"old": true}', encoding="utf-8")

    attempts = {"n": 0}

    def flaky(src, dst):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise PermissionError(13, "in use")
        return real_replace(src, dst)

    monkeypatch.setattr(vg.os, "replace", flaky)
    vg.jdump({"new": 1}, target)
    assert json.loads(target.read_text(encoding="utf-8")) == {"new": 1} and attempts["n"] == 3   # 重試後仍是原子替換

    def always(src, dst):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(vg.os, "replace", always)
    vg.jdump({"newer": 2}, target)                                  # 重試用完：就地寫入，不丟例外
    assert json.loads(target.read_text(encoding="utf-8")) == {"newer": 2}
    assert not (tmp_path / "results.json.tmp").exists()             # 不留暫存檔


def test_trace_summary_sums_cached_tokens_and_marks_an_older_harness_as_not_recorded(tmp_path: Path):
    """cached_tokens 是伺服器從 KV cache 讀到的 prompt token。舊版 harness 的 model_call 沒有這個欄位：
    那是「沒記錄」（None），不是 0，否則 A/B 會把舊版看成「完全沒命中快取」。"""
    _vg, vg = _load_vg()

    def trace(name: str, usages: list[dict]) -> Path:
        d = tmp_path / name / "run-1"
        d.mkdir(parents=True)
        (d / "manifest.json").write_text(json.dumps({"harness_source_sha": "e" * 12}), encoding="utf-8")
        rows = [{"type": "model_call", "usage": u} for u in usages]
        (d / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return tmp_path / name

    new = vg.trace_summary(trace("new", [{"prompt_tokens": 1000, "completion_tokens": 5, "cached_tokens": 0},
                                         {"prompt_tokens": 1200, "completion_tokens": 5, "cached_tokens": 900}]))
    assert new["cached_tokens"] == 900 and new["prompt_tokens"] == 2200
    old = vg.trace_summary(trace("old", [{"prompt_tokens": 1000, "completion_tokens": 5}]))
    assert old["cached_tokens"] is None


def test_compare_shows_the_cache_hit_share_of_each_run(two_versions, capsys, tmp_path: Path):
    """每個 run 一行快取命中比例（cached ÷ prompt，取自 trace）；沒記錄的版本顯示 n/a。"""
    vg = two_versions["vg"]
    template = two_versions["ra"]["runs"][0]
    header = two_versions["ra"]["header"]
    old_run = _derive(template, "t1", "pass", 1010, 1.0, sha="a" * 12)
    old_run["trace"].pop("cached_tokens", None)
    new_run = _derive(template, "t1", "pass", 1010, 1.0, sha="b" * 12)
    new_run["trace"]["cached_tokens"] = 250                     # 1000 prompt tokens, a quarter from the cache
    a = _write_output(vg, tmp_path / "old", header, [old_run])
    b = _write_output(vg, tmp_path / "new", header, [new_run])
    assert vg.main(["compare", str(a), str(b), "--json-out", str(tmp_path / "c.json")]) == 0
    text = capsys.readouterr().out
    runs = json.loads((tmp_path / "c.json").read_text(encoding="utf-8"))["runs"]
    assert [r["cache_hit"] for r in runs] == [None, 0.25]
    assert "cache-hit=n/a" in text and "cache-hit=25.0%" in text
