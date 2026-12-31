"""Targeted unit tests for Round 5 Slice D (input_layer, keymap, settings_cmd)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from prompt_toolkit.input.vt100_parser import Vt100Parser
from prompt_toolkit.key_binding.key_processor import KeyPress
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.controls import DummyControl, FormattedTextControl

from penna.cli.commands.settings_cmd import (
    _as_number,
    _as_positive_int,
    _as_scope,
    _config_reload,
    _set_config_field,
)
from penna.cli.input_layer import InputRouter, WaitingLines
from penna.cli.keymap import CURSOR_MARK, has_caret, install_vt_parser_guard
from penna.cli.panels.panel import ModelsCallbacks, ModelsSnapshot, SettingsPanel
from penna.config.defaults import constant_overrides, set_constant_overrides
from penna.config.specs import CONFIG_SPECS
from penna.context.config import Config
from tests.helpers.settings_panel import make_app


class TestWaitingLines:
    def test_seq_ordering_snapshot_and_callbacks(self) -> None:
        changes: list[int] = []
        seq_counter = [10]

        def alloc() -> int:
            seq_counter[0] += 1
            return seq_counter[0]

        q = WaitingLines(on_change=lambda: changes.append(1), alloc_seq=alloc)
        q.put_nowait("first")
        q.put_with_seq("second", 5)
        q.put_with_seq(None, None)

        assert q.snapshot() == ["first", "second"]
        assert q.snapshot_with_seq() == [(11, "first"), (5, "second")]
        assert q.earliest_seq() == 5
        assert q.peek_highest() == (11, 0)
        assert q.peek_highest(lambda item: item == "second") == (5, 1)
        assert q.peek_highest(lambda item: item == "missing") is None

        popped = q.pop_at(1)
        assert popped == "second"
        assert q.snapshot() == ["first"]

        item1, seq1 = q.get_nowait_with_seq()
        assert (item1, seq1) == ("first", 11)
        item2, seq2 = q.get_nowait_with_seq()
        assert (item2, seq2) == (None, None)
        assert q.earliest_seq() is None
        assert len(changes) == 6

    def test_pop_at_eof_sentinel_raises(self) -> None:
        q = WaitingLines()
        q.put_with_seq(None, None)
        assert q.snapshot() == []
        assert q.earliest_seq() is None
        assert q.peek_highest() is None
        with pytest.raises(ValueError, match="EOF sentinel"):
            q.pop_at(0)


class TestKeymapGuard:
    def test_install_vt_parser_guard_idempotent_and_decodes_sequences(self) -> None:
        assert install_vt_parser_guard() is True
        match_fn_first = Vt100Parser._get_match
        call_fn_first = Vt100Parser._call_handler

        assert install_vt_parser_guard() is True
        assert Vt100Parser._get_match is match_fn_first
        assert Vt100Parser._call_handler is call_fn_first

        received: list[KeyPress] = []
        parser = Vt100Parser(received.append)
        # Legacy Shift+Enter override -> c-j
        parser.feed("\x1b[27;2;13~")
        # Kitty Shift+Enter -> c-j
        parser.feed("\x1b[13;2u")
        # Kitty keypad '1' (57400) -> data replaced with "1"
        parser.feed("\x1b[57400u")
        # Kitty Alt+Enter -> tuple (escape, c-m)
        parser.feed("\x1b[13;3u")
        parser.flush()

        keys = [(kp.key, kp.data) for kp in received]
        assert keys[0][0] == Keys.ControlJ
        assert keys[1][0] == Keys.ControlJ
        assert keys[2] == ("1", "1")
        assert keys[3][0] == Keys.Escape
        assert keys[4][0] == Keys.ControlM

    def test_has_caret_detects_set_cursor_position(self) -> None:
        with_caret = FormattedTextControl(lambda: [(CURSOR_MARK, ""), ("", "hi")])
        without_caret = FormattedTextControl(lambda: [("", "hi")])
        assert has_caret(with_caret) is False
        with_caret.create_content(40, 5)
        without_caret.create_content(40, 5)
        assert has_caret(with_caret) is True
        assert has_caret(without_caret) is False
        assert has_caret(DummyControl()) is False


class TestSettingsCmdHelpers:
    @pytest.mark.parametrize("scope", ["user", "project", "local"])
    def test_as_scope_accepts_valid_scopes(self, scope: str) -> None:
        assert _as_scope(scope) == scope

    def test_as_scope_rejects_invalid_scope(self) -> None:
        with pytest.raises(ValueError, match="未知範圍"):
            _as_scope("workspace")

    def test_as_number_narrowing(self) -> None:
        assert _as_number(42, 0) == 42
        assert _as_number(3.5, 0) == 3.5
        assert _as_number(True, 7) == 7
        assert _as_number(False, 7) == 7
        assert _as_number("12", 9.0) == 9.0
        assert _as_number(None, 5) == 5

    def test_as_positive_int(self) -> None:
        assert _as_positive_int(4) == 4
        assert _as_positive_int(0) is None
        assert _as_positive_int(-2) is None
        assert _as_positive_int(True) is None
        assert _as_positive_int("4") is None
        assert _as_positive_int(None) is None

    def test_set_config_field_valid_and_error_paths(self, tmp_path: Path) -> None:
        cfg = Config(
            base_url="http://127.0.0.1:8080/v1",
            api_key="local",
            model="m1",
            temperature=0.0,
            mode="default",
            workdir=tmp_path,
            context_tokens=100_000,
            max_turns=20,
            max_concurrent_model_calls=2,
        )
        _set_config_field(cfg, "permission_mode", "plan")
        assert cfg.mode == "plan"

        _set_config_field(cfg, "max_turns", 55)
        assert cfg.max_turns == 55

        _set_config_field(cfg, "compact_threshold", 0.75)
        assert cfg.compact_threshold == 0.75

        _set_config_field(cfg, "auto_memory", False)
        assert cfg.auto_memory is False

        _set_config_field(cfg, "extra_body", {"foo": 1})
        assert cfg.extra_body == {"foo": 1}

        _set_config_field(cfg, "top_k", None)
        assert cfg.top_k is None

        with pytest.raises(TypeError):
            _set_config_field(cfg, "max_turns", True)
        with pytest.raises(TypeError):
            _set_config_field(cfg, "compact_threshold", "0.5")
        with pytest.raises(TypeError):
            _set_config_field(cfg, "extra_body", "not-a-dict")
        with pytest.raises(KeyError):
            _set_config_field(cfg, "nonexistent_config_key", 1)

    def test_set_config_field_covers_all_config_specs(self, tmp_path: Path) -> None:
        cfg = Config(
            base_url="http://127.0.0.1:8080/v1",
            api_key="local",
            model="m1",
            temperature=0.0,
            mode="default",
            workdir=tmp_path,
            context_tokens=100_000,
            max_turns=20,
            max_concurrent_model_calls=2,
        )
        for key in CONFIG_SPECS:
            attr = "mode" if key == "permission_mode" else key
            current = getattr(cfg, attr)
            _set_config_field(cfg, key, current)

    def test_config_reload_does_not_attach_undeclared_attrs_on_cfg(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user_dir = tmp_path / "user_home"
        user_dir.mkdir()
        (user_dir / "settings.json").write_text(
            json.dumps({"constants": {"MAX_CONCURRENT_SUBAGENTS": 7, "MAX_BACKGROUND_TASKS": 9}}),
            encoding="utf-8",
        )
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("PENNA_HOME", str(user_dir))

        prev_overrides = dict(constant_overrides())
        try:
            app = make_app(tmp_path)
            assert app.cfg is not None
            assert not hasattr(app.cfg, "max_concurrent_subagents")
            assert not hasattr(app.cfg, "max_background_tasks")
            assert not hasattr(app.cfg, "max_background_tasks_explicit")

            res = _config_reload(app, "")
            assert not res.error

            assert not hasattr(app.cfg, "max_concurrent_subagents")
            assert not hasattr(app.cfg, "max_background_tasks")
            assert not hasattr(app.cfg, "max_background_tasks_explicit")
            assert app.agent.config.max_concurrent_subagents == 7
            assert app.agent.config.max_background_tasks == 9
            assert app.agent.config.max_background_tasks_explicit is True
        finally:
            set_constant_overrides(prev_overrides)


class TestPanelCallbackMarshaling:
    def test_marshal_panel_callbacks_wraps_and_restores_settings_panel(self) -> None:
        snap = ModelsSnapshot(nodes=(), routes=())

        def orig_inspect(name: str) -> tuple[bool, str, str]:
            return True, f"inspect {name}", "green"

        def orig_on_set(key: str, val: object, scope: str) -> tuple[bool, str, str]:
            return True, f"set {key}={val} ({scope})", "green"

        def orig_on_const(name: str, raw: str | None, scope: str) -> tuple[bool, str, str]:
            return True, f"const {name}={raw} ({scope})", "green"

        models_cb = ModelsCallbacks(
            snapshot=lambda: snap,
            on_save_node=lambda cfg, scope, orig: (True, "saved", "green"),
            on_delete_node=lambda name: (True, "deleted", "green"),
            on_set_route=lambda role, node_name, scope: (True, "routed", "green"),
            inspect_delete=orig_inspect,
        )
        panel = SettingsPanel(
            tab="Config",
            views={"Status": lambda w: [], "Usage": lambda w: [], "Stats": lambda w: []},
            rows=lambda: [],
            on_set=orig_on_set,
            constants=lambda: [],
            on_constant=orig_on_const,
            models=models_cb,
        )
        router = InputRouter(console=None, force_fallback=True)
        restorers = router._marshal_panel_callbacks(panel)
        assert len(restorers) == 2
        assert panel.on_set is not orig_on_set
        assert panel.on_constant is not orig_on_const
        assert panel._models is not None
        assert panel._models.inspect_delete is not orig_inspect

        # Calling through the wrapped callbacks works synchronously when no loop is running
        assert panel.on_set("max_turns", 10, "user") == (True, "set max_turns=10 (user)", "green")
        assert panel.on_constant is not None
        assert panel.on_constant("FOO", "1", "user") == (True, "const FOO=1 (user)", "green")
        models_view = panel.get_models()
        assert models_view is not None
        inspect_fn = models_view.inspect_delete
        assert inspect_fn is not None
        assert inspect_fn("node1") == (True, "inspect node1", "green")

        for restore in restorers:
            restore()
        assert panel.on_set is orig_on_set
        assert panel.on_constant is orig_on_const
        assert panel._models.inspect_delete is orig_inspect
