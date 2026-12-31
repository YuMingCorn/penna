"""Property-based and idempotency tests for CLI model_draft, model panel, and print_mode decomposition."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import math
from collections.abc import Sequence
from dataclasses import fields
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from rich.console import Console

import penna.cli.panels.model as model_mod
import penna.cli.panels.model_draft as draft_mod
import penna.cli.print_mode as print_mode_mod
import penna.cli.session_runner as runner_mod
from penna.cli.panels.model import (
    DECODING_PARAM_ORDER,
    PROVIDER_TEMPLATES,
    NodeDraft,
    NodeForm,
    _fmt_default,
    _parse_extra_body,
    apply_template,
    blank_node_draft,
    build_node_config,
    draft_from_node,
    get_draft_field,
    parse_extra_body,
    parse_max_tokens,
    parse_optional_float,
    parse_optional_int,
    parse_slots,
    set_draft_field,
)
from penna.cli.print_mode import PRINT_STDIN_MAX_CHARS, compose_print_prompt, run_init
from penna.config.primitives import PROVIDER_NAMES
from penna.model.node_config import ModelNodeConfig
from penna.model.sampling import Sampling
from penna.model.tiers import MODEL_TIERS, normalize_tier

_VALID_NAME = st.text(
    alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd"), whitelist_characters="-_."),
    min_size=1,
    max_size=24,
)
_EFFORTS = st.sampled_from((None, "none", "minimal", "low", "medium", "high", "xhigh", "max"))
_FINITE_TEMP = st.one_of(
    st.none(),
    st.floats(min_value=0.0, max_value=2.0, allow_nan=False, allow_infinity=False, width=32),
)
_FINITE_PROB = st.one_of(
    st.none(),
    st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False, width=32),
)
_FINITE_PENALTY = st.one_of(
    st.none(),
    st.floats(min_value=-2.0, max_value=2.0, allow_nan=False, allow_infinity=False, width=32),
)
_FINITE_REP = st.one_of(
    st.none(),
    st.floats(min_value=0.25, max_value=10.0, allow_nan=False, allow_infinity=False, width=32),
)
_EXTRA_BODY = st.one_of(
    st.none(),
    st.dictionaries(
        keys=st.sampled_from(("mirostat", "mirostat_tau", "custom_flag", "repeat_last_n")),
        values=st.one_of(st.integers(-10, 100), st.booleans(), st.text(max_size=12)),
        min_size=1,
        max_size=4,
    ),
)


@st.composite
def valid_node_configs(draw: st.DrawFn) -> ModelNodeConfig:
    provider = draw(st.sampled_from(PROVIDER_NAMES))
    base_url = (
        "http://127.0.0.1:8000/v1"
        if provider == "openai"
        else draw(st.sampled_from(("", "https://example.invalid/v1")))
    )
    auth_mode = draw(st.sampled_from(("none", "env", "api_key")))
    if auth_mode == "env":
        api_key_env = "OPENAI_API_KEY"
        api_key = "local"
    elif auth_mode == "api_key":
        api_key_env = ""
        api_key = "sk-test-literal-key-123456"
    else:
        api_key_env = ""
        api_key = "local"

    temp = draw(_FINITE_TEMP)
    sampling = Sampling(
        effort=draw(_EFFORTS),
        temperature=temp,
        top_p=draw(_FINITE_PROB),
        min_p=draw(_FINITE_PROB),
        presence_penalty=draw(_FINITE_PENALTY),
        repetition_penalty=draw(_FINITE_REP),
        top_k=draw(st.one_of(st.none(), st.integers(min_value=0, max_value=500))),
        max_tokens=draw(st.one_of(st.none(), st.integers(min_value=1, max_value=65536))),
        seed=draw(st.one_of(st.none(), st.integers(min_value=-1000, max_value=1000))),
        extra_body=draw(_EXTRA_BODY),
    )
    return ModelNodeConfig(
        name=draw(_VALID_NAME),
        provider=provider,
        base_url=base_url,
        model=draw(st.sampled_from(("", "gpt-5", "qwen2.5-coder:32b"))),
        tier=draw(st.sampled_from(MODEL_TIERS)),
        api_key_env=api_key_env,
        api_key=api_key,
        context_tokens=draw(st.sampled_from((0, 32768, 65536, 131072, 200000))),
        max_concurrency=draw(st.one_of(st.none(), st.integers(min_value=1, max_value=32))),
        timeout_s=draw(
            st.one_of(
                st.none(),
                st.floats(min_value=1.0, max_value=600.0, allow_nan=False, allow_infinity=False, width=32),
            )
        ),
        temperature=temp if temp is not None else 0.0,
        sampling=sampling,
    )


@settings(derandomize=True, deadline=None)
@given(cfg=valid_node_configs())
def test_build_node_config_draft_from_node_roundtrip_idempotency(cfg: ModelNodeConfig) -> None:
    """build_node_config(draft_from_node(cfg)) reproduces an equivalent ModelNodeConfig with zero drift."""
    draft1 = draft_from_node(cfg)
    built1, err1, key1 = build_node_config(draft1)
    assert err1 == "", f"unexpected error on {key1}: {err1}"
    assert built1 == cfg

    # Second round-trip converges identically.
    draft2 = draft_from_node(built1)
    built2, err2, key2 = build_node_config(draft2)
    assert err2 == "", f"unexpected second-pass error on {key2}: {err2}"
    assert built2 == built1


@settings(derandomize=True, deadline=None)
@given(raw=st.text(max_size=80))
def test_parsers_crash_free_on_arbitrary_strings(raw: str) -> None:
    """All numeric and JSON draft parsers never raise on arbitrary inputs."""
    ok_s, val_s = parse_slots(raw)
    assert isinstance(ok_s, bool)
    assert val_s is None or (isinstance(val_s, int) and val_s >= 1)

    ok_m, val_m = parse_max_tokens(raw)
    assert isinstance(ok_m, bool)
    assert val_m is None or (isinstance(val_m, int) and val_m >= 1)

    ok_i, val_i = parse_optional_int(raw, min_value=0)
    assert isinstance(ok_i, bool)
    assert val_i is None or (isinstance(val_i, int) and val_i >= 0)

    ok_f, val_f = parse_optional_float(raw, positive_only=True, strip_suffix="s")
    assert isinstance(ok_f, bool)
    assert val_f is None or (isinstance(val_f, float) and math.isfinite(val_f) and val_f > 0)

    ok_e, val_e = parse_extra_body(raw)
    assert isinstance(ok_e, bool)
    assert val_e is None or isinstance(val_e, dict)


@pytest.mark.parametrize("raw", ["NaN", "inf", "-inf", "Infinity", "-0", "0", "-5.5"])
def test_numeric_parsers_reject_non_finite_and_non_positive(raw: str) -> None:
    ok_f, val_f = parse_optional_float(raw, positive_only=True)
    assert not ok_f and val_f is None

    ok_m, val_m = parse_max_tokens(raw)
    assert not ok_m and val_m is None


@pytest.mark.parametrize(
    "raw",
    [
        "NaN",
        "inf",
        "-inf",
        "Infinity",
        '{"a": NaN}',
        '{"a": Infinity}',
        '{"a": -Infinity}',
        "[1, 2, 3]",
        '"just-a-string"',
        "123",
    ],
)
def test_parse_extra_body_rejects_non_finite_and_non_object_inputs(raw: str) -> None:
    ok_e, val_e = parse_extra_body(raw)
    assert not ok_e and val_e is None


@settings(derandomize=True, deadline=None)
@given(
    timeout=st.one_of(st.none(), st.floats(allow_nan=True, allow_infinity=True)),
    extra_body=st.text(max_size=40),
    name=st.text(max_size=20),
)
def test_build_node_config_crash_free_on_invalid_drafts(
    timeout: float | None,
    extra_body: str,
    name: str,
) -> None:
    draft = blank_node_draft()
    draft.name = name
    draft.base_url = "http://127.0.0.1:8000/v1"
    draft.timeout_s = timeout
    draft.extra_body = extra_body
    cfg, err, key = build_node_config(draft)
    if err:
        assert cfg is None
        assert isinstance(key, str) and key != ""
    else:
        assert isinstance(cfg, ModelNodeConfig)


@settings(derandomize=True, deadline=None)
@given(
    tpl_idx=st.integers(min_value=0, max_value=len(PROVIDER_TEMPLATES) - 1),
    existing=st.frozensets(
        st.sampled_from(
            (
                "ollama",
                "ollama-2",
                "ollama-3",
                "local",
                "local-2",
                "claude",
                "claude-2",
                "gemini",
                "openai",
                "other",
            )
        )
    ),
)
def test_apply_template_deterministic_and_non_colliding(tpl_idx: int, existing: frozenset[str]) -> None:
    tpl = PROVIDER_TEMPLATES[tpl_idx]
    d1 = apply_template(blank_node_draft(), tpl, existing=existing)
    d2 = apply_template(blank_node_draft(), tpl, existing=existing)
    assert d1 == d2
    assert d1.name not in existing
    assert d1.provider == tpl.provider
    assert d1.tier == normalize_tier(tpl.tier)


def test_get_and_set_draft_field_full_coverage() -> None:
    draft = blank_node_draft()
    expected_editable = {f.name for f in fields(NodeDraft) if f.name != "base"}
    assert set(DECODING_PARAM_ORDER).issubset(expected_editable)

    sample_values: dict[str, object] = {
        "name": "node-a",
        "provider": "anthropic",
        "base_url": "https://api.example.invalid",
        "model": "claude-sonnet-4-5",
        "tier": "primary",
        "auth_mode": "env",
        "api_key_env": "ANTHROPIC_API_KEY",
        "api_key": "sk-secret",
        "context_tokens": 131072,
        "custom_ctx": True,
        "max_concurrency": 4,
        "decoding_expanded": True,
        "timeout_s": 90.0,
        "effort": "high",
        "temperature": 0.6,
        "top_p": 0.9,
        "top_k": 40,
        "min_p": 0.05,
        "presence_penalty": 0.2,
        "repetition_penalty": 1.1,
        "max_tokens": 4096,
        "seed": 42,
        "extra_body": '{"mirostat": 2}',
    }
    assert set(sample_values) == expected_editable

    for key, val in sample_values.items():
        set_draft_field(draft, key, val)
        got = get_draft_field(draft, key)
        if key == "tier":
            assert got == "tier1"
        else:
            assert got == val

    with pytest.raises(KeyError):
        get_draft_field(draft, "nonexistent_field")
    assert get_draft_field(draft, "nonexistent_field", "fallback") == "fallback"

    with pytest.raises(KeyError):
        set_draft_field(draft, "nonexistent_field", "x")
    with pytest.raises(TypeError):
        set_draft_field(draft, "context_tokens", True)
    with pytest.raises(TypeError):
        set_draft_field(draft, "temperature", "hot")
    with pytest.raises(TypeError):
        set_draft_field(draft, "name", 123)


@settings(derandomize=True, deadline=None)
@given(cli_prompt=st.text(max_size=60), stdin_text=st.text(max_size=60))
def test_compose_print_prompt_properties(cli_prompt: str, stdin_text: str) -> None:
    result = compose_print_prompt(cli_prompt, stdin_text)
    head = cli_prompt.strip()
    piped = stdin_text.strip()
    if head and piped:
        assert result.startswith(head)
        assert "<stdin>\n" in result and "\n</stdin>" in result
    elif piped:
        assert result == piped
    else:
        assert result == head


class _StubInitHost:
    def __init__(self) -> None:
        self.error_calls: list[tuple[list[str], str]] = []

    def print_errors(self, console: Console, errors: Sequence[str], label: str = "設定檔讀取失敗") -> None:
        if errors:
            self.error_calls.append((list(errors), label))


def test_run_init_idempotent_and_preserves_env_and_unrelated_nodes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    penna_home = tmp_path / "penna_home"
    monkeypatch.setenv("PENNA_HOME", str(penna_home))
    monkeypatch.chdir(tmp_path)

    # Pre-seed an existing .env to verify run_init never overwrites it.
    penna_home.mkdir(parents=True, exist_ok=True)
    env_file = penna_home / ".env"
    original_env_text = "# custom user env\nOPENAI_API_KEY=existing-user-key\n"
    env_file.write_text(original_env_text, encoding="utf-8")

    args = argparse.Namespace(
        base_url="http://127.0.0.1:8000/v1",
        model="qwen2.5-coder:32b",
        api_key="should-not-overwrite-existing-env",
    )
    host = _StubInitHost()

    buf1 = io.StringIO()
    rc1 = run_init(args, Console(file=buf1, highlight=False), host=host)
    assert rc1 == 0
    assert env_file.read_text(encoding="utf-8") == original_env_text

    settings_path = penna_home / "settings.json"
    data1 = json.loads(settings_path.read_text(encoding="utf-8"))
    assert data1["models"]["nodes"]["default"]["base_url"] == "http://127.0.0.1:8000/v1"
    assert data1["models"]["nodes"]["default"]["model"] == "qwen2.5-coder:32b"

    # Add an unrelated node and re-run init with identical flags -> converges without clobbering.
    data1["models"]["nodes"]["other"] = {"base_url": "http://127.0.0.1:11434/v1", "tier": "tier2"}
    settings_path.write_text(json.dumps(data1, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    before_second = json.loads(settings_path.read_text(encoding="utf-8"))

    buf2 = io.StringIO()
    rc2 = run_init(args, Console(file=buf2, highlight=False), host=host)
    assert rc2 == 0
    assert env_file.read_text(encoding="utf-8") == original_env_text
    after_second = json.loads(settings_path.read_text(encoding="utf-8"))
    assert after_second == before_second
    assert after_second["models"]["nodes"]["other"]["base_url"] == "http://127.0.0.1:11434/v1"


def test_run_init_rejects_url_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna_home"))
    args = argparse.Namespace(
        base_url="http://user:secretpass@127.0.0.1:8000/v1",
        model="",
        api_key="",
    )
    buf = io.StringIO()
    rc = run_init(args, Console(file=buf, highlight=False), host=_StubInitHost())
    assert rc == 1


def test_facade_reexports_and_cancel_probe_narrowing() -> None:
    # Model panel facade compatibility.
    assert model_mod.NodeDraft is draft_mod.NodeDraft
    assert model_mod.build_node_config is draft_mod.build_node_config
    assert model_mod.get_draft_field is draft_mod.get_draft_field
    assert model_mod.set_draft_field is draft_mod.set_draft_field
    assert _parse_extra_body is parse_extra_body
    assert _fmt_default is draft_mod.fmt_default

    # Session runner facade compatibility for cli/app.py.
    assert runner_mod.run_init is print_mode_mod.run_init
    assert runner_mod.run_print_mode is print_mode_mod.run_print_mode
    assert runner_mod.compose_print_prompt is print_mode_mod.compose_print_prompt
    assert runner_mod.PRINT_STDIN_MAX_CHARS == PRINT_STDIN_MAX_CHARS
    assert runner_mod.read_piped_stdin is print_mode_mod.read_piped_stdin

    # NodeForm.cancel_probe cancels an active task cleanly and increments generation.
    async def _run_cancel_check() -> None:
        form = NodeForm(blank_node_draft())
        gate = asyncio.Event()
        task = asyncio.create_task(gate.wait())
        form._probe_task = task
        form.cancel_probe()
        assert form._probe_task is None
        assert form._probe_gen == 1
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run_cancel_check())
