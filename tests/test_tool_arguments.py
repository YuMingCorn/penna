"""工具參數驗證（tools.schema.validate_args 與執行器的兩個解析點）：模型給錯型別時，看到的是哪個欄位、期望什麼、收到什麼；
能無損轉型的（"5" → 5）直接執行；MCP 的任意 JSON Schema 不被誤擋；延遲載入、還沒啟用的工具有錯時多一句 ToolSearch 提示。"""

from __future__ import annotations

import json

import pytest

from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.executor import StreamingToolExecutor, ToolCallState
from penna.runtime.hooks import HookDispatcher
from penna.runtime.loop import query
from penna.permission.engine import Decision
from penna.tools.base import Tool, ToolRegistry, obj
from penna.tools.schema import validate_args

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, call, text


# ---- validate_args：純函式 ---------------------------------------------------------------

SCHEMA = obj({
    "name": {"type": "string"},
    "count": {"type": "integer"},
    "ratio": {"type": "number"},
    "flag": {"type": "boolean"},
    "tags": {"type": "array", "items": {"type": "string"}},
    "ids": {"type": "array", "items": {"type": "integer"}},
    "opts": {"type": "object"},
    "mode": {"type": "string", "enum": ["fast", "slow"]},
}, ["name"])


def check(args: dict, schema: dict = SCHEMA):
    return validate_args(schema, args)


def test_a_missing_required_field_is_named_with_its_expected_type():
    _, errors = check({})
    assert errors == ["missing required argument(s): name (string)"]


def test_numbers_written_as_text_are_converted():
    fixed, errors = check({"name": "a", "count": "5", "ratio": "2.5"})
    assert errors == [] and fixed["count"] == 5 and type(fixed["count"]) is int
    assert fixed["ratio"] == 2.5
    assert check({"name": "a", "ratio": "3"})[0]["ratio"] == 3
    assert check({"name": "a", "count": " 7 "})[0]["count"] == 7
    assert check({"name": "a", "count": 5.0})[0]["count"] == 5 and type(check({"name": "a", "count": 5.0})[0]["count"]) is int


@pytest.mark.parametrize("bad", ["abc", "5.5", 5.5, "", "1e400", [], {}])
def test_a_value_that_is_not_an_integer_names_the_field_the_type_and_the_value(bad):
    fixed, errors = check({"name": "a", "count": bad})
    assert len(errors) == 1 and errors[0].startswith("count: expected integer, received ")
    assert json.dumps(bad) in errors[0]
    assert fixed["count"] == bad   # 錯誤時不改值


def test_python_true_is_not_an_integer_or_a_number():
    for field in ("count", "ratio"):
        _, errors = check({"name": "a", field: True})
        assert errors == [f"{field}: expected {'integer' if field == 'count' else 'number'}, received true"]
        _, errors = check({"name": "a", field: False})
        assert len(errors) == 1


def test_booleans_accept_true_and_false_text_but_not_numbers_or_other_words():
    assert check({"name": "a", "flag": "true"})[0]["flag"] is True
    assert check({"name": "a", "flag": " False "})[0]["flag"] is False
    assert check({"name": "a", "flag": True})[0]["flag"] is True
    for bad in ("yes", 1, 0, "1"):
        assert check({"name": "a", "flag": bad})[1] == [f"flag: expected boolean, received {json.dumps(bad)}"]


def test_a_json_text_holding_an_array_or_object_is_parsed_and_a_single_value_becomes_a_list():
    fixed, errors = check({"name": "a", "tags": '["x", "y"]', "opts": '{"k": 1}'})
    assert errors == [] and fixed["tags"] == ["x", "y"] and fixed["opts"] == {"k": 1}
    assert check({"name": "a", "tags": "solo"})[0]["tags"] == ["solo"]
    assert check({"name": "a", "tags": "[not json"})[0]["tags"] == ["[not json"]
    assert check({"name": "a", "opts": {"k": 1}})[0]["opts"] == {"k": 1}


def test_an_object_field_rejects_text_that_is_not_a_json_object():
    for bad in ("plain", "[1]", ["a"], 5):
        _, errors = check({"name": "a", "opts": bad})
        assert len(errors) == 1 and errors[0].startswith("opts: expected object, received ")


def test_array_items_are_converted_and_checked_one_level_with_their_index():
    fixed, errors = check({"name": "a", "ids": ["1", 2, "3"]})
    assert errors == [] and fixed["ids"] == [1, 2, 3]
    _, errors = check({"name": "a", "ids": [1, "x", True]})
    assert errors == ['ids[1]: expected integer, received "x"', "ids[2]: expected integer, received true"]
    assert check({"name": "a", "ids": "4"})[0]["ids"] == [4]   # 單一值包成清單後，元素照樣轉型


def test_enum_values_are_listed_when_the_model_gives_another_one():
    assert check({"name": "a", "mode": "fast"})[1] == []
    _, errors = check({"name": "a", "mode": "medium"})
    assert errors == ['mode: expected one of "fast", "slow", received "medium"']
    long_enum = obj({"m": {"type": "string", "enum": [str(i) for i in range(20)]}})
    assert check({"m": "zz"}, long_enum)[1][0].endswith('…, received "zz"')


def test_enum_does_not_treat_true_as_one():
    schema = obj({"n": {"enum": [0, 1]}})
    assert check({"n": 1}, schema)[1] == []
    assert len(check({"n": True}, schema)[1]) == 1


def test_a_string_field_is_never_parsed_as_json_and_numbers_become_text():
    fixed, errors = check({"name": "[1, 2]"})
    assert errors == [] and fixed["name"] == "[1, 2]"
    fixed, errors = check({"name": 42})
    assert errors == [] and fixed["name"] == "42"
    assert check({"name": True})[1] == ["name: expected string, received true"]
    assert check({"name": {"a": 1}})[1] == ['name: expected string, received {"a": 1}']


def test_null_is_passed_through_for_the_tool_to_judge():
    fixed, errors = check({"name": None, "count": None, "tags": None})
    assert errors == [] and fixed == {"name": None, "count": None, "tags": None}
    assert check({"name": "a", "ids": [None]})[1] == []


def test_long_received_values_are_shortened_in_the_message():
    _, errors = check({"name": "a", "count": "x" * 500})
    assert len(errors[0]) < 120 and errors[0].endswith('…')


def test_the_arguments_given_are_not_modified():
    args = {"name": "a", "count": "5", "tags": "x"}
    fixed, _ = check(args)
    assert args == {"name": "a", "count": "5", "tags": "x"} and fixed is not args


def test_unknown_arguments_and_properties_without_a_schema_pass():
    fixed, errors = check({"name": "a", "extra": "x", "count": 1}, obj({"name": {"type": "string"}}))
    assert errors == [] and fixed["extra"] == "x"


# ---- MCP 伺服器的任意 JSON Schema：看不懂的放行，只擋明確的不符 -------------------------------------

MCP_SCHEMA = {
    "type": "object",
    "properties": {
        "owner": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "repo": {"$ref": "#/$defs/Repo"},
        "labels": {"oneOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}]},
        "limit": {"type": ["integer", "null"]},
        "note": {"type": "string", "nullable": True},
        "mixed": {"allOf": [{"type": "integer"}], "type": "integer"},
        "weird": {"type": "file"},
        "free": {},
        "state": {"const": "open"},
        "when": {"type": "string", "if": {"minLength": 1}, "then": {"pattern": "^2"}},
        "page": {"type": "integer", "minimum": 1},
        "tuple": {"type": "array", "items": [{"type": "string"}, {"type": "integer"}]},
        "anyItems": {"type": "array", "items": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
    },
    "required": ["repo"],
    "$defs": {"Repo": {"type": "object", "properties": {"name": {"type": "string"}}}},
}


def test_schemas_with_any_of_ref_type_lists_and_nullable_pass_through_unchanged():
    args = {"owner": 7, "repo": "not an object", "labels": 3, "limit": "10", "note": None, "mixed": "x",
            "weird": 1, "free": [1], "state": "closed", "when": 5, "tuple": ["a", "b"], "anyItems": [None, 1.5, {}]}
    fixed, errors = validate_args(MCP_SCHEMA, args)
    assert errors == [] and fixed == args


def test_an_mcp_schema_still_catches_a_clear_mismatch_next_to_the_ones_it_cannot_judge():
    fixed, errors = validate_args(MCP_SCHEMA, {"repo": "r", "owner": 1, "page": "abc"})
    assert errors == ['page: expected integer, received "abc"']
    assert validate_args(MCP_SCHEMA, {"page": "2", "repo": {}})[0]["page"] == 2
    assert validate_args(MCP_SCHEMA, {})[1] == ["missing required argument(s): repo"]


def test_a_schema_that_is_not_an_object_schema_does_not_break_validation():
    for odd in (None, [], "string", {"type": "object"}, {"properties": []}, {"required": "name"}):
        assert validate_args(odd, {"a": 1})[1] == [] and validate_args(odd, {"a": 1})[0] == {"a": 1}


def test_properties_nested_below_the_first_level_are_not_checked():
    schema = obj({"rows": {"type": "array", "items": {"type": "object",
                                                       "properties": {"n": {"type": "integer"}}, "required": ["n"]}}})
    fixed, errors = validate_args(schema, {"rows": [{"n": "not a number"}, {}]})
    assert errors == [] and fixed == {"rows": [{"n": "not a number"}, {}]}
    assert validate_args(schema, {"rows": [3]})[1] == ["rows[0]: expected object, received 3"]


def test_built_in_tool_schemas_accept_their_own_documented_arguments():
    from penna.tools import default_tools

    reg = default_tools()
    cases = {"Read": {"file_path": "a", "offset": 1, "limit": 5}, "Grep": {"pattern": "x", "output_mode": "count"},
             "AggregateCells": {"file_path": "a", "ranges": ["A1:B2"], "match_value": 3},
             "Bash": {"command": "ls", "run_in_background": True}}
    for name, args in cases.items():
        fixed, errors = validate_args(reg.get(name).parameters, args)
        assert errors == [] and fixed == args, name


# ---- 執行器：early launch 與 finish 兩個解析點 -------------------------------------------------------

async def _allow(tool, args, messages):
    return Decision("allow")


class _Perms:
    def suggest_rules(self, at, tool, args):
        return []

    def persists(self, tool):
        return False

    def remember(self, at, tool, args):
        return None

    def mode_default_ask(self, at, tool, args, d):
        return False

    def convert_ask(self, at, tool, args, d):
        return d


def counter(name="Count", *, defer=False, read_only=True) -> tuple[Tool, list]:
    seen: list = []

    async def run(args, ctx):
        seen.append(args)
        return f"counted {args['n']!r}"

    return Tool(name, "d", obj({"n": {"type": "integer"}, "label": {"type": "string"}}, ["n"]), run,
                kind="read", read_only=read_only, defer=defer), seen


def executor(tmp_path, *tools) -> StreamingToolExecutor:
    agent = make_agent(tmp_path, FakeModel(), session=Session(tmp_path / "s.jsonl", persist=False))
    agent.services.permissions = _Perms()
    return StreamingToolExecutor(ToolRegistry().add(*tools), agent, HookDispatcher(tmp_path), _allow)


async def drain(ex, calls):
    return [e async for e in ex.finish(calls)]


def results(events):
    return [e for e in events if isinstance(e, ev.ToolResult)]


def pending(i, name, raw):
    return ToolCallState(id=f"c{i}", name=name, raw_args=raw, index=i)


@pytest.mark.asyncio
async def test_early_launch_waits_when_an_argument_needs_converting_and_finish_converts_it(tmp_path):
    tool, seen = counter()
    ex = executor(tmp_path, tool)
    assert ex.maybe_launch(0, "c0", "Count", '{"n": "5"}') is False   # 要轉型：交給 finish
    events = await drain(ex, [pending(0, "Count", '{"n": "5"}')])
    assert seen == [{"n": 5}] and type(seen[0]["n"]) is int
    assert results(events)[0].content == "counted 5" and not results(events)[0].is_error


@pytest.mark.asyncio
async def test_early_launch_still_starts_a_call_whose_arguments_are_already_valid(tmp_path):
    tool, seen = counter()
    ex = executor(tmp_path, tool)
    assert ex.maybe_launch(0, "c0", "Count", '{"n": 5, "label": "x"}') is True
    events = await drain(ex, [pending(0, "Count", '{"n": 5, "label": "x"}')])
    assert len(seen) == 1 and results(events)[0].content == "counted 5"


@pytest.mark.asyncio
async def test_early_launch_leaves_a_call_with_a_float_or_bool_in_an_integer_field_to_finish(tmp_path):
    for raw in ('{"n": 5.0}', '{"n": true}', '{"n": "x"}', '{}'):
        tool, _ = counter()
        assert executor(tmp_path, tool).maybe_launch(0, "c0", "Count", raw) is False, raw


@pytest.mark.asyncio
async def test_the_error_names_each_field_its_expected_type_and_what_the_model_sent(tmp_path):
    tool, seen = counter()
    ex = executor(tmp_path, tool)
    events = await drain(ex, [pending(0, "Count", '{"n": "many", "label": ["a"]}')])
    content = results(events)[0].content
    assert results(events)[0].is_error and seen == []
    assert content == ('Error: invalid arguments for Count:\n'
                       '- n: expected integer, received "many"\n'
                       '- label: expected string, received ["a"]\n'
                       'Call the tool again with valid arguments.')


@pytest.mark.asyncio
async def test_a_missing_argument_is_reported_the_same_way(tmp_path):
    tool, _ = counter()
    content = results(await drain(executor(tmp_path, tool), [pending(0, "Count", "{}")]))[0].content
    assert content.startswith("Error: invalid arguments for Count:") and "missing required argument(s): n (integer)" in content
    assert content.endswith("Call the tool again with valid arguments.")


@pytest.mark.asyncio
async def test_broken_json_keeps_its_own_message(tmp_path):
    tool, _ = counter()
    content = results(await drain(executor(tmp_path, tool), [pending(0, "Count", '{"n": ')]))[0].content
    assert content.startswith("Error: invalid arguments for Count:") and content.endswith("a valid JSON object.")


@pytest.mark.asyncio
async def test_json_repairs_and_type_conversion_work_together(tmp_path):
    tool, seen = counter()
    ex = executor(tmp_path, tool)
    await drain(ex, [pending(0, "Count", '```json\n{"n": "8",}\n```')])
    assert seen == [{"n": 8}]


@pytest.mark.asyncio
async def test_a_deferred_tool_that_is_not_loaded_tells_the_model_to_call_tool_search(tmp_path):
    tool, seen = counter("mcp__gh__count", defer=True)
    ex = executor(tmp_path, tool)
    content = results(await drain(ex, [pending(0, "mcp__gh__count", '{"n": "abc"}')]))[0].content
    assert content.endswith("Call the tool again with valid arguments. "
                            "Its full schema is not loaded: call ToolSearch with select:mcp__gh__count first.")
    assert seen == [] and not ex.registry.is_active("mcp__gh__count")


@pytest.mark.asyncio
async def test_a_loaded_deferred_tool_and_a_normal_tool_get_no_tool_search_hint(tmp_path):
    tool, _ = counter("mcp__gh__count", defer=True)
    plain, _ = counter("Count")
    ex = executor(tmp_path, tool, plain)
    ex.registry.activate(["mcp__gh__count"])
    for name in ("mcp__gh__count", "Count"):
        content = results(await drain(ex, [pending(0, name, '{"n": "abc"}')]))[0].content
        assert "ToolSearch" not in content


@pytest.mark.asyncio
async def test_a_deferred_tool_called_with_valid_arguments_runs_and_becomes_active(tmp_path):
    tool, seen = counter("mcp__gh__count", defer=True)
    ex = executor(tmp_path, tool)
    assert not ex.registry.is_active("mcp__gh__count")
    events = await drain(ex, [pending(0, "mcp__gh__count", '{"n": "3"}')])
    assert seen == [{"n": 3}] and results(events)[0].content == "counted 3"
    assert ex.registry.is_active("mcp__gh__count")
    assert [s["function"]["name"] for s in ex.registry.schemas(include_deferred=False)] == ["mcp__gh__count"]


@pytest.mark.asyncio
async def test_a_deferred_tool_launched_early_becomes_active_too(tmp_path):
    tool, seen = counter("mcp__gh__count", defer=True)
    ex = executor(tmp_path, tool)
    assert ex.maybe_launch(0, "c0", "mcp__gh__count", '{"n": 3}') is True
    await drain(ex, [pending(0, "mcp__gh__count", '{"n": 3}')])
    assert seen == [{"n": 3}] and ex.registry.is_active("mcp__gh__count")


@pytest.mark.asyncio
async def test_a_denied_deferred_call_does_not_become_active(tmp_path):
    tool, seen = counter("mcp__gh__count", defer=True)

    async def deny(tool, args, messages):
        return Decision("deny", "no")

    agent = make_agent(tmp_path, FakeModel(), session=Session(tmp_path / "s.jsonl", persist=False))
    agent.services.permissions = _Perms()
    ex = StreamingToolExecutor(ToolRegistry().add(tool), agent, HookDispatcher(tmp_path), deny)
    await drain(ex, [pending(0, "mcp__gh__count", '{"n": 3}')])
    assert seen == [] and not ex.registry.is_active("mcp__gh__count")


# ---- 整個迴圈：模型看到的 ------------------------------------------------------------------------------

def mcp_style_tool() -> tuple[Tool, list]:
    seen: list = []

    async def run(args, ctx):
        seen.append(args)
        return "ok"

    schema = {"type": "object", "required": ["repo"],
              "properties": {"repo": {"$ref": "#/$defs/Repo"}, "owner": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                             "limit": {"type": ["integer", "null"]}},
              "$defs": {"Repo": {"type": "object"}}}
    return Tool("mcp__gh__issues", "Search issues", schema, run, kind="other", read_only=True, defer=True), seen


@pytest.mark.asyncio
async def test_a_model_that_calls_a_not_yet_loaded_mcp_tool_blind_gets_the_schema_next_turn(tmp_path):
    tool, seen = mcp_style_tool()
    model = FakeModel(call("mcp__gh__issues", {"repo": "r", "owner": 5, "limit": "10"}), text("done"))
    agent = make_agent(tmp_path, model, tools=[tool], session=Session.create(tmp_path),
                       permissions=scoped_engine(tmp_path, "default", allow=["mcp__gh__issues"]))
    events = [e async for e in query("find issues", agent)]
    assert seen == [{"repo": "r", "owner": 5, "limit": "10"}]   # anyOf / type 清單的欄位原樣交給工具
    assert not next(e for e in events if isinstance(e, ev.ToolResult)).is_error
    names = lambda tools: {t["function"]["name"] for t in tools}   # noqa: E731
    assert "mcp__gh__issues" not in names(model.tools[0]) and "mcp__gh__issues" in names(model.tools[1])


@pytest.mark.asyncio
async def test_a_model_that_guesses_wrong_arguments_is_sent_to_tool_search(tmp_path):
    tool, seen = mcp_style_tool()
    model = FakeModel(call("mcp__gh__issues", {"owner": "x"}), text("done"))
    agent = make_agent(tmp_path, model, tools=[tool], session=Session.create(tmp_path),
                       permissions=scoped_engine(tmp_path, "default", allow=["mcp__gh__issues"]))
    events = [e async for e in query("find issues", agent)]
    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert result.is_error and "missing required argument(s): repo" in result.content
    assert "call ToolSearch with select:mcp__gh__issues first." in result.content
    assert seen == []


# ---- 模型卡在重複輸出時會給的怪值：驗證只回報不符，絕不丟例外 -----------------------------------------------

@pytest.mark.parametrize("field, value, kind", [
    ("count", "9" * 5000, "integer"),        # int() 拒絕超過 4300 位的數字字串
    ("ratio", "9" * 5000, "number"),
    ("count", "1e99999", "integer"),
    ("tags", "[" * 100_000, None),            # 巢狀過深的 JSON 文字：當成單一值包進清單
    ("opts", "{\"a\":" * 100_000, "object"),
])
def test_absurd_values_are_reported_or_kept_never_raised(field, value, kind):
    fixed, errors = check({"name": "a", field: value})
    if kind is None:
        assert errors == [] and fixed[field] == [value]
    else:
        assert len(errors) == 1 and errors[0].startswith(f"{field}: expected {kind}, received ")
        assert len(errors[0]) < 120


def test_a_number_too_large_to_become_text_is_reported_not_raised():
    fixed, errors = check({"name": 10 ** 400})
    assert len(errors) == 1 and errors[0].startswith("name: expected string, received ")
    assert check({"name": "a", "count": 10 ** 400})[1] == []   # 已經是整數：不用轉


@pytest.mark.asyncio
async def test_a_call_with_an_absurd_number_comes_back_as_an_error_result(tmp_path):
    tool, seen = counter()
    raw = json.dumps({"n": "9" * 5000})
    events = await drain(executor(tmp_path, tool), [pending(0, "Count", raw)])
    result = results(events)[0]
    assert result.is_error and result.content.startswith("Error: invalid arguments for Count:") and seen == []
