"""scripts/replay_compaction.py: splitting a recorded compaction request, the identifier rule, retention, the replay with a
fake model, and the local-only endpoint guard. The fixtures are small synthetic traces; no real trace and no model is needed."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from penna.context.compact import kept_tail_note, summary_instruction
from penna.model.client import OpenAIModel
from penna.runtime import events as ev

from .fake import chunk, sse_transport


def _load():
    path = Path(__file__).resolve().parents[1] / "scripts" / "replay_compaction.py"
    spec = importlib.util.spec_from_file_location("replay_compaction", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


rc = _load()
SHARD = f"{rc.MARKER}\nWrite part of a structured summary: sections 1 and 2.\nDo not call tools."


def call(name: str, **args: Any) -> dict[str, Any]:
    return {"id": f"c-{name}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


CONV: list[dict[str, Any]] = [
    {"role": "user", "content": "Fix `parse_header` in src/app/core.py:42 and keep the ValueError handling. See /d/proj/docs/guide.md"},
    {"role": "assistant", "content": "I will read src/app/core.py first.",
     "tool_calls": [call("Read", file_path="D:\\proj\\src\\app\\core.py"),
                    call("Bash", command="cd /d/proj && uv run pytest tests/test_core.py -q && git status")]},
    {"role": "tool", "tool_call_id": "c-Read", "content": "Traceback: KeyError in src/app/other.py:7 (E501)"},
    {"role": "assistant", "content": "Found the bug in `HeaderCache.evict`; the fix is in core.py."},
]
TOOLS = [{"type": "function", "function": {"name": "Read", "parameters": {}}}]


def doc(conv: list[dict[str, Any]] = CONV, instruction: str = SHARD, response: str = "", merged: bool = False) -> dict[str, Any]:
    messages = [{"role": "system", "content": "You are a test agent."}, *conv]
    if merged:
        messages[-1] = {**messages[-1], "role": "user", "content": f"{messages[-1]['content']}\n\n{instruction}"}
    else:
        messages.append({"role": "user", "content": instruction})
    usage = {"prompt_tokens": 1, "completion_tokens": 1} if response else {}   # a finished reply has server usage
    return {"role": "compact", "agent": "lead", "messages": messages, "tools": TOOLS, "response": response, "error": "",
            "usage": usage}


def write_trace(root: Path, docs: dict[str, dict[str, Any]]) -> Path:
    requests = root / "traces" / "run1" / "requests"
    requests.mkdir(parents=True)
    for name, d in docs.items():
        (requests / name).write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    return root


def keys(idents: list[Any], kind: str) -> set[str]:
    return {x.key for x in idents if x.kind == kind}


# ---- splitting ----------------------------------------------------------------------------------------------------

def test_split_instruction_when_it_is_its_own_message():
    head, instruction = rc.split_instruction(doc()["messages"])
    assert head == doc()["messages"][:-1] and instruction == SHARD


def test_split_instruction_when_it_is_merged_into_the_last_user_message():
    conv = [*CONV[:-1], {"role": "user", "content": "now do the second part"}]
    head, instruction = rc.split_instruction(doc(conv, merged=True)["messages"])
    assert head[-1] == {"role": "user", "content": "now do the second part"} and instruction == SHARD


def test_the_current_six_section_instruction_is_split_and_its_focus_text_found():
    instruction = summary_instruction("keep every path", kept_tail_note(CONV[3], 1))
    unit, _ = rc.parse_request(doc(instruction=instruction), "x")
    assert unit.kept == 1 and unit.extra == "keep every path" and not unit.warnings and unit.conv == CONV
    conv = [*CONV[:3], {"role": "user", "content": "go on"}]
    merged, _ = rc.parse_request(doc(conv, summary_instruction("", kept_tail_note(None, 0)), merged=True), "x")
    assert merged.conv == conv and merged.kept == 0 and merged.extra == ""


def test_split_instruction_fails_loudly_without_the_instruction():
    with pytest.raises(ValueError):
        rc.split_instruction([{"role": "user", "content": "hello"}])
    with pytest.raises(ValueError):
        rc.split_instruction([{"role": "assistant", "content": rc.MARKER}])


# ---- identifiers --------------------------------------------------------------------------------------------------

def test_paths_are_normalised_and_line_references_are_kept():
    ids = rc.extract_identifiers(CONV)
    assert {"d:/proj/src/app/core.py", "d:/proj/docs/guide.md", "src/app/core.py", "src/app/other.py"} <= keys(ids, "path")
    assert keys(ids, "pathline") == {"src/app/core.py:42", "src/app/other.py:7"}


def test_relative_paths_with_one_letter_folders_and_unix_drive_spelling():
    ids = rc.extract_identifiers([{"role": "user", "content": "edit ./a/b.py and ../y/z.py, C:\\x\\y.py and /d/q/r.py"}])
    assert keys(ids, "path") == {"./a/b.py", "../y/z.py", "c:/x/y.py", "d:/q/r.py"}


def test_hash_and_standard_names_are_not_error_codes():
    text = {"role": "assistant", "content": "SHA256 ISO8601 HTTP404 A100 H200 but E501, B006, H301 and TS2322 fail"}
    assert keys(rc.extract_identifiers([text]), "error") == {"e501", "b006", "h301", "ts2322"}


@pytest.mark.parametrize("quote", ["`", "'", '"', "(", "[", "<", "*"])
def test_a_unix_drive_path_in_a_summary_matches_after_any_opening_character(quote):
    ids = rc.extract_identifiers(CONV[:1])
    s = rc.score(f"see {quote}/d/proj/docs/guide.md{quote}", ids, 1)
    assert "path:guide.md" not in s["missed"] and s["exact"][0] >= 1


def test_symbols_come_from_text_and_backticks_not_from_shell_scripts():
    script = {"role": "assistant", "content": "",
              "tool_calls": [call("Bash", command="python - <<'EOF'\nlocal_var = 1\nEOF"), call("Edit", pattern="def build_index")]}
    ids = rc.extract_identifiers([*CONV, script])
    assert {"parse_header", "headercache.evict", "build_index"} <= keys(ids, "symbol")
    assert "local_var" not in keys(ids, "symbol")
    assert "python" in keys(ids, "command")


def test_commands_are_program_and_subcommand_and_skip_navigation():
    assert rc._commands("cd /d/proj && uv run pytest -q | tail -3; git status") == ["uv run", "git status"]
    assert rc._commands("FOO=1 sudo ls -la; echo 'git push' && for x in 1 2; do rm -rf build; done") == ["rm"]


def test_strata_separate_what_was_done_from_what_was_only_read():
    ids = {(x.kind, x.key): x for x in rc.extract_identifiers(CONV)}
    assert ids[("path", "src/app/other.py")].sources == {"result"}
    assert ids[("error", "keyerror")].sources == {"result"} and ids[("error", "e501")].sources == {"result"}
    assert ids[("path", "d:/proj/docs/guide.md")].sources == {"user"}
    assert ids[("command", "git status")].sources == {"call"}
    assert ids[("symbol", "headercache.evict")].sources == {"assistant"}


def test_harness_wrappers_and_recovery_headers_are_not_typed_user_text():
    user = "Please check tools/lint.py\n\n<skill name=\"x\">uses helper_func in tools/x.py</skill>"
    header = "<conversation-summary>\nold notes on src/old_part.py\n</conversation-summary>\n<end-of-recovery-header/>\n\nthen do_this"
    ids = {(x.kind, x.key): x for x in rc.extract_identifiers(
        [{"role": "user", "content": user}, {"role": "user", "content": header}])}
    assert ids[("path", "tools/lint.py")].sources == {"user"}
    assert ids[("path", "tools/x.py")].sources == {"result"} and ("symbol", "helper_func") not in ids
    assert ids[("path", "src/old_part.py")].sources == {"result"}
    assert ids[("symbol", "do_this")].sources == {"user"}
    assert rc.split_user("<conversation-summary>\nunfinished header")[0] == ""


def test_tool_call_arguments_skip_bulky_values():
    big = {"role": "assistant", "content": "",
           "tool_calls": [call("Write", file_path="docs/new_page.md", content="see src/deep/inside.py and body_text")]}
    ids = rc.extract_identifiers([big])
    assert keys(ids, "path") == {"docs/new_page.md"} and not keys(ids, "symbol")


# ---- retention ----------------------------------------------------------------------------------------------------

def test_retention_counts_whole_tokens_and_file_names_once():
    ids = rc.extract_identifiers(CONV)
    summary = "Edited `src/app/core.py:42` and parse_header; checked guide.md with `git status`. KeyError seen. headercache.evict2"
    s = rc.score(summary, ids, len(CONV))
    missed = set(s["missed"])
    assert "path:core.py" not in missed and "pathline:src/app/core.py:42" not in missed
    assert "symbol:parse_header" not in missed and "command:git status" not in missed
    assert "symbol:headercache.evict" in missed          # headercache.evict2 is another token
    assert "command:uv run" in missed
    assert s["headline"][1] < s["exact"][1]               # d:/proj/src/app/core.py and src/app/core.py are one file name
    # user: core.py, core.py:42, guide.md, parse_header, ValueError (only ValueError is missing); result-only: other.py,
    # other.py:7, KeyError, E501 (only KeyError is in the summary)
    assert s["by_source"]["user"] == [4, 5] and s["result_only"] == [1, 4]


def test_tail_counts_only_identifiers_seen_in_the_newest_quarter():
    s = rc.score("headercache.evict", rc.extract_identifiers(CONV), len(CONV))
    # the newest quarter is the last message: core.py, headercache and headercache.evict; the summary has the two symbols
    assert s["tail"] == [2, 3]


def test_windows_and_posix_spellings_match():
    s = rc.score("The file is D:\\proj\\docs\\guide.md.", rc.extract_identifiers(CONV[:1]), 1)
    assert "path:guide.md" not in s["missed"]


# ---- units --------------------------------------------------------------------------------------------------------

def test_shards_of_one_conversation_are_one_unit(tmp_path):
    other = [CONV[0], {"role": "assistant", "content": "a different conversation about main.rs"}]
    root = write_trace(tmp_path, {"000010-compact.json": doc(response="part one"), "000011-compact.json": doc(response="part two"),
                                  "000012-compact.json": doc(other), "000013-notes.json": doc()})
    units = rc.load_units([root])
    assert sorted(len(u.recorded) for u in units) == [1, 2]
    two = max(units, key=lambda u: len(u.recorded))
    assert rc.baseline(two)["headline"][1] > 0 and two.conv == CONV and two.tools == TOOLS


def test_zip_file_and_single_file_inputs(tmp_path):
    path = tmp_path / "one-compact.json"
    path.write_text(json.dumps(doc()), encoding="utf-8")
    z = tmp_path / "traces.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("traces/run1/requests/000001-compact.json", json.dumps(doc()))
        f.writestr("traces/run1/events.jsonl", "{}")
    assert len(rc.load_units([path])) == 1 and len(rc.load_units([z])) == 1
    assert len(rc.load_units([path, z])) == 1 and len(rc.load_units([path, z])[0].recorded) == 2


def test_unreadable_files_are_skipped_with_a_message(tmp_path, capsys):
    bad = tmp_path / "bad-compact.json"
    bad.write_text("{not json", encoding="utf-8")
    assert rc.load_units([bad]) == [] and "skip" in capsys.readouterr().err


def test_kept_tail_is_rebuilt_excluded_and_extra_text_is_split_off(tmp_path):
    note = kept_tail_note(CONV[2], 2)
    instruction = f"{rc.MARKER}\nsummarise.\n\n{note}\n\nAdditional instructions:\nkeep every path"
    unit, _ = rc.parse_request(doc(instruction=instruction), "x")
    assert unit.kept == 2 and unit.summarised == CONV[:2] and unit.extra == "keep every path" and not unit.warnings
    assert unit.kept_note == note
    assert "src/app/other.py" not in keys(rc.extract_identifiers(unit.summarised), "path")
    odd, _ = rc.parse_request(doc(instruction=f"{rc.MARKER}\nThe newest 2 messages stay in the conversation."), "x")
    assert odd.warnings


# ---- the request that is replayed ---------------------------------------------------------------------------------

def test_replayed_request_keeps_prefix_and_tools_and_swaps_the_instruction():
    unit, _ = rc.parse_request(doc(), "x")
    new = unit.request(rc.PROMPTS["new"])
    old = unit.request(rc.PROMPTS["old"])
    assert new[:-1] == old[:-1] == doc()["messages"][:-1]
    assert new[-1] == {"role": "user", "content": summary_instruction("", kept_tail_note(None, 0))}
    assert old[-1]["content"] == rc.OLD_SUMMARY_PROMPT + "\n\n" + kept_tail_note(None, 0)
    assert "four exact labeled sections" in old[-1]["content"] and "## Context Compaction" in new[-1]["content"]
    assert rc.PROMPTS["new"] is summary_instruction


def test_a_trailing_user_message_gets_the_instruction_merged_in():
    conv = [*CONV[:-1], {"role": "user", "content": "go on"}]
    unit, _ = rc.parse_request(doc(conv, merged=True), "x")
    request = unit.request(rc.PROMPTS["new"])
    assert len(request) == len(conv) + 1 and request[-1]["content"].startswith("go on\n\n## Context Compaction")


def test_extra_instructions_are_dropped_unless_kept():
    unit, _ = rc.parse_request(doc(instruction=f"{rc.MARKER}\n\nAdditional instructions:\nkeep every path"), "x")
    assert "keep every path" not in unit.instruction(rc.PROMPTS["old"])
    assert unit.instruction(rc.PROMPTS["old"], keep_extra=True).endswith("Additional instructions:\nkeep every path")
    assert "Focus: keep every path" in unit.instruction(rc.PROMPTS["new"], keep_extra=True)


def test_prompt_from_a_file(tmp_path):
    path = tmp_path / "p.txt"
    path.write_text("Summarise tersely.\n", encoding="utf-8")
    assert rc.file_prompt(str(path))("", "NOTE") == "Summarise tersely.\n\nNOTE"


# ---- replay with a fake model -------------------------------------------------------------------------------------

class Fake:
    """Answers by prompt: the old four-label prompt gets reply_old, anything else reply_new. mode picks a failure."""

    def __init__(self, reply_old: str = "", reply_new: str = "", mode: str = "") -> None:
        self.reply_old, self.reply_new, self.mode = reply_old, reply_new, mode
        self.requests: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []
        self.raw_dir: Path | None = None
        self.raw_seen: list[int] = []   # how many raw reply files exist when each request arrives

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]):
        self.requests.append((messages, tools))
        if self.raw_dir is not None:
            self.raw_seen.append(len(list(self.raw_dir.glob("*.json"))) if self.raw_dir.exists() else 0)
        if self.mode == "hang":
            await asyncio.sleep(30)
        if self.mode == "boom":
            raise RuntimeError("server went away")
        if self.mode == "tool":
            yield ev.ToolCallStart(index=0, id="c1", name="Read")
        elif self.mode == "cut":
            yield ev.TextDelta(text="partial")
            yield ev.StreamDone(finish_reason="length")
            return
        else:
            text = self.reply_old if "four exact labeled sections" in messages[-1]["content"] else self.reply_new
            if text:
                yield ev.TextDelta(text=text)
            yield ev.Usage(prompt_tokens=123, completion_tokens=45, total_tokens=168, cached_tokens=100)
        yield ev.StreamDone(finish_reason="stop")


def replay(model: Fake, unit: Any, name: str = "new", timeout: float = 5) -> Any:
    reply = asyncio.run(rc.replay_one(model, unit, name, rc.PROMPTS[name], 1, timeout))
    rc.score_reply(reply, unit)
    return reply


def test_replay_scores_the_summary_and_records_usage():
    unit, _ = rc.parse_request(doc(), "x")
    model = Fake(reply_old="core.py only", reply_new="core.py, parse_header, git status, uv run, guide.md")
    new = replay(model, unit, "new")
    assert new.status == "ok" and (new.prompt_tokens, new.completion_tokens, new.cached_tokens) == (123, 45, 100)
    assert model.requests[0][1] == TOOLS and model.requests[0][0][0]["role"] == "system"
    old = replay(model, unit, "old")
    assert rc.pct(new.score["headline"]) > rc.pct(old.score["headline"])   # type: ignore[operator]
    assert old.instruction == rc.old_summary_instruction("", kept_tail_note(None, 0))


@pytest.mark.parametrize("mode,status", [("tool", "tool_call"), ("cut", "cut"), ("boom", "error: RuntimeError: server went away")])
def test_failed_replies_are_failures_not_zero_retention(mode, status):
    unit, _ = rc.parse_request(doc(), "x")
    reply = replay(Fake(mode=mode), unit)
    assert reply.status == status and reply.score == {} and reply.summary == ""


def test_empty_reply_and_timeout():
    unit, _ = rc.parse_request(doc(), "x")
    assert replay(Fake(), unit).status == "empty"
    assert replay(Fake(mode="hang"), unit, timeout=0.05).status == "timeout"


def test_paired_difference_skips_small_units_and_a_unit_with_no_ok_reply_says_so():
    unit, _ = rc.parse_request(doc(), "x")
    old = replay(Fake(reply_old="core.py"), unit, "old")
    new = replay(Fake(reply_new="core.py parse_header git status uv run guide.md"), unit, "new")
    agg = rc.summarise([unit], [old, new])
    assert agg["paired"]["units"] == 1 and agg["paired"]["headline"] > 0
    assert "percentage points" in rc.render([unit], [old, new], 1)
    tiny, _ = rc.parse_request(doc([CONV[0]]), "x")
    assert rc.MIN_IDS > 3 and rc.summarise([tiny], [replay(Fake(reply_new="core.py"), tiny, "new")])["by_prompt"]["new"]["units"] == 0
    failed = replay(Fake(mode="cut"), unit)
    assert "all replies failed" in rc.render([unit], [failed], 1)


def test_a_unit_whose_replies_all_fail_still_counts_in_its_prompts_totals():
    unit, _ = rc.parse_request(doc(), "x")
    good = replay(Fake(reply_old="core.py"), unit, "old")
    cut = replay(Fake(mode="cut"), unit, "new")
    agg = rc.summarise([unit], [good, cut])
    assert agg["by_prompt"]["new"]["units"] == 1 and agg["by_prompt"]["new"]["units_with_replies"] == 0
    assert (agg["by_prompt"]["new"]["ok"], agg["by_prompt"]["new"]["total"]) == (0, 1)
    assert agg["paired"]["units"] == 0


def test_a_unit_without_tools_gets_no_call_no_tool_note():
    bare = {**doc(instruction=f"{rc.MARKER}\nsummarise."), "tools": []}
    unit, _ = rc.parse_request(bare, "x")
    assert unit.kept_note == "" and "call no tool" not in unit.instruction(rc.PROMPTS["new"])
    assert "call no tool" in rc.parse_request(doc(), "x")[0].instruction(rc.PROMPTS["new"])


def test_cut_recorded_replies_are_left_out_of_the_baseline():
    finished = doc(response="core.py parse_header")
    cut = {**doc(response="git status uv run guide.md"), "usage": {}}
    unit, first = rc.parse_request(finished, "a")
    unit.recorded += [first, rc.parse_request(cut, "b")[1]]
    s = rc.baseline(unit)
    assert "command:git status" in s["missed"] and "symbol:parse_header" not in s["missed"]
    assert "1/2 (20 chars)" in rc.render([unit], [], 0)


def test_the_real_model_client_sends_the_instruction_tools_and_sampling_and_reads_the_reply():
    unit, _ = rc.parse_request(doc(), "x")
    sent: list[dict[str, Any]] = []
    usage = {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}
    transport = sse_transport([chunk("core.py parse_header", finish="stop"), {"choices": [], "usage": usage}], requests=sent)
    args = type("Args", (), dict(base_url="http://127.0.0.1:8080/v1", model="m", temperature=0.6, max_tokens=777, timeout=5))()
    model = rc._build_model(args, transport=transport)
    (reply,) = asyncio.run(rc.run(model, [unit], {"new": rc.PROMPTS["new"]}, 1, 5, False, log=lambda line: None))
    body = next(b for b in sent if "messages" in b)
    assert body["tools"] == TOOLS and body["temperature"] == 0.6 and body["max_tokens"] == 777 and body["model"] == "m"
    assert body["messages"][0]["role"] == "system" and body["messages"][-1]["content"] == reply.instruction
    assert reply.status == "ok" and reply.summary == "core.py parse_header" and reply.completion_tokens == 4
    assert reply.score["headline"][0] > 0


def test_the_two_prompts_run_in_alternating_order_across_repeats(tmp_path):
    unit, _ = rc.parse_request(doc(), "x")
    model = Fake(reply_old="a", reply_new="b")
    asyncio.run(rc.run(model, [unit], rc.PROMPTS, 2, 5, False, log=lambda line: None))
    sent = ["old" if "four exact labeled sections" in m[-1]["content"] else "new" for m, _ in model.requests]
    assert sent == ["old", "new", "new", "old"]


def test_failures_stay_out_of_the_means_and_show_in_ok_over_total():
    unit, _ = rc.parse_request(doc(), "x")
    good = replay(Fake(reply_new="core.py parse_header"), unit)
    good2 = replay(Fake(reply_new="core.py parse_header git status"), unit)
    bad = replay(Fake(mode="cut"), unit)
    agg = rc.summarise([unit], [good, good2, bad])
    (row,) = agg["rows"]
    assert (row["ok"], row["total"]) == (2, 3) and row["headline_sd"] is not None
    assert row["headline"] == pytest.approx((rc.pct(good.score["headline"]) + rc.pct(good2.score["headline"])) / 2)  # type: ignore[operator]
    assert "2/3" in rc.render([unit], [good, good2, bad], 3)


# ---- endpoint guard and the command line --------------------------------------------------------------------------

@pytest.mark.parametrize("url", ["http://127.0.0.1:8080/v1", "http://localhost:8000/v1", "http://10.161.135.149:8080/v1",
                                 "http://192.168.0.5/v1", "http://[::1]:8080/v1"])
def test_local_endpoints_are_accepted(url):
    rc.check_endpoint(url)


@pytest.mark.parametrize("url", ["https://api.anthropic.com/v1", "https://api.openai.com/v1", "https://example.googleapis.com/v1",
                                 "http://8.8.8.8:8080/v1", "http://llm.example.org/v1", "nonsense"])
def test_remote_endpoints_are_refused(url):
    with pytest.raises(ValueError):
        rc.check_endpoint(url)


def test_a_dns_name_needs_allow_remote_but_a_cloud_host_never_passes():
    rc.check_endpoint("http://gpu-box.lan:8080/v1", allow_remote=True)
    for url in ("https://api.anthropic.com/v1", "https://api.anthropic.com./v1", "https://API.ANTHROPIC.COM/v1",
                "http://169.254.169.254/v1"):
        with pytest.raises(ValueError):
            rc.check_endpoint(url, allow_remote=True)


def test_main_without_a_base_url_sends_nothing_and_prints_units_and_baseline(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(rc, "_build_model", lambda args: pytest.fail("no model without --base-url"))
    root = write_trace(tmp_path, {"000010-compact.json": doc(response="core.py parse_header")})
    assert rc.main([str(root)]) == 0
    out = capsys.readouterr().out
    assert "## Units" in out and "## Baseline" in out and "## Replay" not in out
    assert rc.main([str(root), "--out", str(tmp_path / "off")]) == 0
    assert json.loads((tmp_path / "off" / "results.json").read_text(encoding="utf-8"))["baseline"]


def test_main_names_an_unknown_prompt(tmp_path, capsys):
    root = write_trace(tmp_path, {"000010-compact.json": doc()})
    assert rc.main([str(root), "--base-url", "http://127.0.0.1:8080/v1", "--prompts", "old,bogus"]) == 2
    assert "unknown prompt 'bogus'" in capsys.readouterr().err


def test_main_refuses_a_cloud_endpoint_and_stops_when_the_server_is_down(tmp_path, capsys, monkeypatch):
    root = write_trace(tmp_path, {"000010-compact.json": doc()})
    assert rc.main([str(root), "--base-url", "https://api.anthropic.com/v1"]) == 2
    assert "cloud" in capsys.readouterr().err

    async def down(base_url: str) -> str:
        return "ConnectError: refused"
    monkeypatch.setattr(rc, "_reachable", down)
    monkeypatch.setattr(rc, "_build_model", lambda args: pytest.fail("nothing may be sent"))
    assert rc.main([str(root), "--base-url", "http://127.0.0.1:9/v1"]) == 3
    assert "not reachable" in capsys.readouterr().err


def test_main_runs_all_prompts_and_repeats_and_keeps_raw_outputs(tmp_path, capsys, monkeypatch):
    root = write_trace(tmp_path, {"000010-compact.json": doc(), "000011-compact.json": doc(response="x")})
    model = Fake(reply_old="core.py", reply_new="core.py parse_header")
    out = tmp_path / "out"
    model.raw_dir = out / "raw"

    async def up(base_url: str) -> str:
        return ""
    monkeypatch.setattr(rc, "_reachable", up)
    monkeypatch.setattr(rc, "_build_model", lambda args: model)
    assert rc.main([str(root), "--base-url", "http://127.0.0.1:8080/v1", "--repeats", "2", "--out", str(out)]) == 0
    assert len(model.requests) == 4                                      # one unit x two prompts x two repeats
    assert model.raw_seen == [0, 1, 2, 3]                                # each raw reply is on disk before the next call
    raw = sorted(p.name for p in (out / "raw").iterdir())
    assert len(raw) == 4 and raw[0].endswith("__new__r1.json")
    first = json.loads((out / "raw" / raw[0]).read_text(encoding="utf-8"))
    assert first["summary"] == "core.py parse_header" and first["status"] == "ok" and first["score"]["headline"][1] > 0
    results = json.loads((out / "results.json").read_text(encoding="utf-8"))
    assert {r["prompt"] for r in results["rows"]} == {"old", "new"} and len(results["units"]) == 1
    assert "## Per prompt" in (out / "report.md").read_text(encoding="utf-8")
    assert "## Per prompt" in capsys.readouterr().out
