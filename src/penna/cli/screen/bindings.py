"""Key binding registration helpers for FullScreen."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, is_searching
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys

from ...config.primitives import env_first
from ..keymap import (
    ACTIVITY_VIEWER_KEY,
    add_ignore_alt_chords,
    add_prompt_bindings,
    add_screen_action_bindings,
    delete_selection,
    menu_open,
)
from ..tui_state import Focus
from .controls import CANCEL_ESCALATE_NOTICE, CANCEL_ESCALATE_S, SECOND_PRESS_S

if TYPE_CHECKING:
    from .fullscreen import FullScreen


def build_key_bindings(screen: FullScreen) -> KeyBindings:
    kb = KeyBindings()

    def at(*focuses: Focus) -> Condition:
        return Condition(lambda: screen.focus() in focuses)

    confirming_exit = Condition(lambda: screen._confirm_exit_count is not None)
    shutting_down = Condition(lambda: screen._shutting_down)
    picking = Condition(screen._picking)          # 焦點在 APPROVAL、而且是選單（不是文字提問或自由輸入）
    asking = at(Focus.APPROVAL)
    paneling = at(Focus.MODAL)
    composing = at(Focus.AUTOCOMPLETE, Focus.RUNNING, Focus.COMPOSER) & ~confirming_exit & ~shutting_down
    in_footer = Condition(lambda: screen._footer_sel is not None) & composing
    formless = Condition(lambda: screen.form is None)     # AskUser 表單的按鍵由 add_form_bindings 處理
    editing = ((composing & ~in_footer) | asking) & ~picking & formless & ~confirming_exit & ~shutting_down
    empty_box = Condition(lambda: not screen.input_area.text)
    questioning = Condition(lambda: screen.question is not None)
    free_typing = Condition(lambda: screen.question is not None and bool(screen.question.choices)
                            and screen.question.free_mode)
    filters = {
        "confirming_exit": confirming_exit, "shutting_down": shutting_down,
        "picking": picking, "asking": asking, "paneling": paneling,
        "composing": composing, "in_footer": in_footer, "formless": formless,
        "editing": editing, "empty_box": empty_box,
        "questioning": questioning, "free_typing": free_typing,
    }
    finish_exit = bind_composer_keys(screen, kb, filters)
    bind_footer_keys(screen, kb, filters)
    bind_picker_keys(screen, kb, filters)
    bind_exit_confirm_keys(screen, kb, filters, finish_exit)
    screen._kb = kb
    return kb


def bind_composer_keys(screen: FullScreen, kb: KeyBindings, filters: dict[str, Any]) -> Callable[..., None]:
    confirming_exit = filters["confirming_exit"]
    shutting_down = filters["shutting_down"]
    picking = filters["picking"]
    asking = filters["asking"]
    paneling = filters["paneling"]
    composing = filters["composing"]
    in_footer = filters["in_footer"]
    formless = filters["formless"]
    editing = filters["editing"]

    @kb.add("enter", filter=editing)
    def _enter(event):
        buf = screen.input_area.buffer
        state = buf.complete_state
        if state is not None and state.completions and screen.question is None:
            chosen = state.current_completion or screen._unambiguous(buf, state.completions)
            if chosen is not None:
                screen._commit_completion(chosen, submit_if_command=True)
                return
        screen._submit()

    @kb.add("c-i", filter=editing & Condition(lambda: screen.question is None and menu_open(screen.input_area.buffer)))
    def _tab_complete(event):
        buf = screen.input_area.buffer
        state = buf.complete_state
        if state is not None and state.completions:
            chosen = state.current_completion or state.completions[0]
            screen._commit_completion(chosen, submit_if_command=False)

    def _cycle(event):
        if screen.on_cycle_mode is not None:
            screen.notice = screen.on_cycle_mode()
            screen._status_cache = (-1e9, -1, 0, [])

    add_prompt_bindings(kb, on_cycle_mode=_cycle, filter=editing)
    add_ignore_alt_chords(kb, filter=composing)   # 沒綁定的 Alt+鍵不能拆成 Esc（中斷）加那個鍵

    @kb.add("escape", "a", filter=composing)
    def _open_deferred_approval(event):
        if not screen.open_deferred_approval():
            screen.notice = "目前沒有待核准的背景權限請求"
            screen.app.invalidate()

    @kb.add("pageup")
    def _page_up(event):
        screen.scroll(screen.transcript.height - 1)

    @kb.add("pagedown")
    def _page_down(event):
        screen.scroll(-(screen.transcript.height - 1))

    @kb.add("c-o", filter=~paneling)
    def _toggle_expand(event):
        if screen.on_toggle_expand is not None:
            screen.transcript.hold_top(screen.on_toggle_expand)
            screen._clear_unseen()
            screen.app.invalidate()

    @kb.add(Keys.BracketedPaste, filter=composing)
    def _paste(event):
        text = event.data.replace("\r\n", "\n").replace("\r", "\n")
        buf = screen.input_area.buffer
        delete_selection(buf)
        buf.insert_text(screen._collapse_paste(text))

    @kb.add(Keys.BracketedPaste, filter=asking & ~picking & formless)
    def _paste_answer(event):
        # 文字提問與自由輸入：貼上取代選取的文字（prompt_toolkit 預設的貼上只會插入）
        buf = screen.input_area.buffer
        delete_selection(buf)
        buf.insert_text(event.data.replace("\r\n", "\n").replace("\r", "\n"))

    @kb.add("c-l")
    def _redraw(event):
        event.app.renderer.clear()      # 終端機被別的程式寫亂時，整個畫面重畫一次
        event.app.invalidate()

    @kb.add("?", filter=composing & ~in_footer & Condition(lambda: not screen.input_area.text))
    def _shortcuts(event):
        screen.show_shortcuts = not screen.show_shortcuts

    scrolling = ~Condition(screen._editing_field)

    @kb.add("c-home", filter=scrolling)
    def _to_top(event):
        screen.scroll_to_top()

    @kb.add("c-end", filter=scrolling)
    def _to_bottom(event):
        screen.scroll_to_bottom()

    def armed(key: str) -> bool:
        return (screen._armed is not None and screen._armed[0] == key
                and screen.clock() - screen._armed[1] <= SECOND_PRESS_S[key])

    def second(key: str) -> bool:
        """這一次是不是 key 的第二次按下；不是的話記下這一次。中間打了字就從頭算（_drop_notice）。"""
        if armed(key):
            screen._armed = None
            return True
        screen._armed = (key, screen.clock())
        return False

    def interrupt() -> bool:
        if screen.on_interrupt is not None and screen.on_interrupt():
            if screen._cancel_started_at is None:
                screen._cancel_started_at = screen.clock()
                screen._cancel_escalated = False
            screen.notice = "已中斷這次請求"
            return True
        return False

    def _trigger_rewind() -> None:
        screen._armed = None
        screen.notice = ""
        if screen.on_rewind is not None:
            screen.on_rewind()
        else:
            screen._deliver("/rewind")

    @kb.add("escape", filter=composing & ~in_footer)
    def _escape_composer(event):
        buf = screen.input_area.buffer
        if screen.show_shortcuts:
            screen.show_shortcuts = False
        elif menu_open(buf):
            buf.cancel_completion()
        elif screen._request_running:
            interrupt()
        elif buf.text:
            buf.reset()
            screen._armed = None
            screen._last_esc = 0.0
            screen._on_draft_changed(buf)
            screen.notice = "已清空輸入"
        else:
            if second("escape"):
                screen._last_esc = 0.0
                _trigger_rewind()
            else:
                screen._last_esc = screen.clock()
                screen.notice = "再按一次 Esc 進入回溯"

    @kb.add("escape", "escape", filter=composing & ~in_footer)
    def _double_escape_composer(event):
        buf = screen.input_area.buffer
        if screen.show_shortcuts:
            screen.show_shortcuts = False
        elif menu_open(buf):
            buf.cancel_completion()
        elif screen._request_running:
            interrupt()
        elif buf.text:
            buf.reset()
            screen._armed = None
            screen._last_esc = 0.0
            screen._on_draft_changed(buf)
            screen.notice = "已清空輸入"
        else:
            screen._last_esc = 0.0
            _trigger_rewind()

    @kb.add("c-g", filter=composing & ~in_footer & ~is_searching)
    async def _open_external_editor(event):
        if (
            not screen._vt
            and screen.editor_runner is None
            and screen.editor_command is None
            and not env_first("VISUAL", "EDITOR")
        ):
            screen.notice = "非互動終端不支援預設外部編輯器"
            screen.app.invalidate()
            return
        await screen.open_external_editor()

    def _finish_exit(*, forced: bool) -> None:
        screen._confirm_exit_count = None
        screen._confirm_exit_forced = False
        screen.notice = ""
        if forced:
            screen._trigger_forced_exit()
            return
        screen._deliver(None)

    def _try_exit(*, forced: bool = False) -> None:
        live = screen.live_background_count() if screen.live_background_count is not None else 0
        if live > 0:
            screen._confirm_exit_count = live
            screen._confirm_exit_forced = forced
            screen.notice = f"尚有 {live} 個背景工作執行中，按 y 或 Ctrl+C 強制中止並離開，其他鍵返回"
            screen.app.invalidate()
            return
        _finish_exit(forced=forced)

    @kb.add("c-c", filter=shutting_down, eager=True)
    def _ctrl_c_shutdown(event):
        screen._trigger_forced_exit()

    @kb.add("c-c", filter=is_searching & ~shutting_down, eager=True)
    def _ctrl_c_search(event):
        from prompt_toolkit import search as pt_search

        pt_search.stop_search()
        screen._armed = None
        screen.notice = ""
        screen.app.invalidate()

    @kb.add("c-c", filter=~is_searching & ~confirming_exit & ~shutting_down)
    def _ctrl_c(event):
        buf = screen.input_area.buffer
        if not screen._request_running:
            screen.reset_cancel_state()
        if screen.question is not None:
            screen._fail_question()
        elif screen._footer_sel is not None:
            screen._select_footer(None)
        elif menu_open(buf):
            buf.cancel_completion()
        elif buf.text:
            running = screen._request_running
            buf.reset()
            screen._on_draft_changed(buf)
            if running:
                screen.notice = "再按一次 Ctrl-C 中斷"
        elif screen.starting_up:
            screen._trigger_forced_exit()
        elif screen._request_running and screen._cancel_started_at is not None:
            if screen._cancel_escalated:
                screen._trigger_forced_exit()
            elif screen.clock() - screen._cancel_started_at >= CANCEL_ESCALATE_S:
                screen._cancel_escalated = True
                screen.notice = CANCEL_ESCALATE_NOTICE
                screen.app.invalidate()
            else:
                interrupt()
        elif interrupt():
            pass
        elif second("c-c"):
            _try_exit(forced=True)
        else:
            screen.notice = "再按一次 Ctrl-C 離開"

    @kb.add("c-d", filter=~confirming_exit & ~shutting_down)
    def _ctrl_d(event):
        buf = screen.input_area.buffer
        if screen.question is not None:
            screen._fail_question()
        elif buf.text:
            buf.delete(1)
        elif second("c-d"):
            _try_exit(forced=False)
        else:
            screen.notice = "再按一次 Ctrl-D 離開"

    @kb.add("up", filter=composing & ~in_footer & Condition(lambda: not screen.input_area.text))
    def _pull_back(event):
        buf = screen.input_area.buffer
        line = screen.take_back()
        if line is None:
            buf.auto_up(count=event.arg)
            return
        shown = screen.collapse_known_pastes(line)
        buf.document = Document(shown, cursor_position=len(shown))

    return _finish_exit


def bind_footer_keys(screen: FullScreen, kb: KeyBindings, filters: dict[str, Any]) -> None:
    paneling = filters["paneling"]
    composing = filters["composing"]
    in_footer = filters["in_footer"]
    empty_box = filters["empty_box"]

    @kb.add("down", filter=composing & empty_box & ~in_footer & Condition(lambda: bool(screen._footer_selectable())))
    def _enter_footer(event):
        rows = screen._footer_selectable()
        if rows:
            screen._footer_order = [str(getattr(r, "name", r)) for r in rows]
            screen._select_footer(screen._footer_order[0])

    @kb.add("up", filter=in_footer)
    @kb.add("k", filter=in_footer)
    def _footer_up(event):
        rows = screen._footer_selectable()
        if not rows:
            screen._select_footer(None)
            return
        ids = [str(getattr(r, "name", r)) for r in rows]
        screen._footer_order = ids
        if screen._footer_sel not in ids:
            screen._select_footer(ids[0])
            return
        idx = ids.index(screen._footer_sel)
        screen._select_footer(None if idx <= 0 else ids[idx - 1])

    @kb.add("down", filter=in_footer)
    @kb.add("j", filter=in_footer)
    def _footer_down(event):
        rows = screen._footer_selectable()
        if not rows:
            screen._select_footer(None)
            return
        ids = [str(getattr(r, "name", r)) for r in rows]
        screen._footer_order = ids
        if screen._footer_sel not in ids:
            screen._select_footer(ids[0])
            return
        idx = ids.index(screen._footer_sel)
        if idx + 1 < len(ids):
            screen._select_footer(ids[idx + 1])

    @kb.add("g", filter=in_footer)
    @kb.add("home", filter=in_footer)
    def _footer_first(event):
        rows = screen._footer_selectable()
        if rows:
            ids = [str(getattr(r, "name", r)) for r in rows]
            screen._footer_order = ids
            screen._select_footer(ids[0])

    @kb.add("G", filter=in_footer)
    @kb.add("end", filter=in_footer)
    def _footer_last(event):
        rows = screen._footer_selectable()
        if rows:
            ids = [str(getattr(r, "name", r)) for r in rows]
            screen._footer_order = ids
            screen._select_footer(ids[-1])

    @kb.add("enter", filter=in_footer)
    @kb.add("right", filter=in_footer)
    def _footer_open_detail(event):
        sel = screen._resolve_footer_sel()
        if sel is None:
            return
        screen.open_activity_viewer(initial_id=sel, initial_subview="detail")

    @kb.add("escape", filter=in_footer, eager=True)
    @kb.add("q", filter=in_footer)
    def _footer_exit(event):
        screen._select_footer(None)

    for _ignored in ("left", "tab", "s-tab", "space", "backspace", "delete", "insert"):
        @kb.add(_ignored, filter=in_footer)
        def _footer_ignore(event):
            pass

    @kb.add("<any>", filter=in_footer)
    def _footer_any(event):
        data = event.data or ""
        if len(data) != 1 or ord(data) <= 32 or not data.isprintable():
            return
        screen._select_footer(None)
        buf = screen.input_area.buffer
        delete_selection(buf)
        buf.insert_text(data)

    add_screen_action_bindings(
        kb,
        on_toggle_select_mode=lambda event: screen.toggle_select_mode(),
        on_copy_last=lambda event: screen.copy_last_response(),
        on_background_agent=lambda event: screen._background_foreground_agents(),
        filter=~paneling,
        can_background=Condition(lambda: screen._request_running),
        empty_input=empty_box & ~in_footer,
    )

    @kb.add(*ACTIVITY_VIEWER_KEY, filter=composing)
    def _open_activity_viewer(event):
        screen.open_activity_viewer()

    @kb.add("c-t", filter=composing)
    def _toggle_tasks(event):
        screen.show_tasks = not screen.show_tasks
        screen.mark_dirty("tasks")
        screen.app.invalidate()


def bind_picker_keys(screen: FullScreen, kb: KeyBindings, filters: dict[str, Any]) -> None:
    picking = filters["picking"]
    asking = filters["asking"]
    questioning = filters["questioning"]
    free_typing = filters["free_typing"]

    @kb.add("up", filter=picking)
    def _up(event):
        q = screen.question
        q.index = (q.index - 1) % len(q.choices)
        q.highlight()

    @kb.add("down", filter=picking)
    def _down(event):
        q = screen.question
        if q.allow_free_text and q.index == len(q.choices) - 1:
            q.free_mode = True              # 最後一個選項往下：自由輸入列
        else:
            q.index = (q.index + 1) % len(q.choices)
            q.highlight()

    @kb.add("up", filter=free_typing)
    def _back_to_choices(event):
        q = screen.question
        q.free_mode = False
        q.index = len(q.choices) - 1
        q.highlight()

    @kb.add("enter", filter=picking)
    def _pick_enter(event):
        if screen._settled():
            screen._pick(screen.question.index)

    @kb.add("c-i", filter=picking & Condition(lambda: screen.question.allow_free_text))
    def _free_text(event):
        if screen._settled():
            screen.question.free_mode = True

    @kb.add("escape", filter=asking & questioning)
    def _escape(event):
        q = screen.question
        if q.free_mode:
            q.free_mode = False
            screen.input_area.buffer.reset()
        else:
            screen._fail_question()

    @kb.add("<any>", filter=picking)
    def _hotkey(event):
        ch = event.data
        q = screen.question
        if not ch or len(ch) != 1 or ord(ch) < 32 or not screen._settled():
            return
        if q.allow_free_text and ch == ":":
            q.free_mode = True              # 和 Tab 一樣只是跳過去，: 不算進文字
            return
        if ch.isdigit():
            if len(q.choices) <= 9 and 1 <= int(ch) <= len(q.choices):
                screen._pick(int(ch) - 1)
            elif q.allow_free_text:
                q.free_mode = True
                buf = screen.input_area.buffer
                delete_selection(buf)
                buf.insert_text(ch)
            return
        for i, c in enumerate(q.choices):
            if c.key.lower() == ch.lower():
                screen._pick(i)
                return
        if q.allow_free_text and ch.isprintable():
            q.free_mode = True              # 不是選項鍵：直接跳到自由輸入列，這個字就是開頭
            buf = screen.input_area.buffer
            delete_selection(buf)
            buf.insert_text(ch)


def bind_exit_confirm_keys(
    screen: FullScreen,
    kb: KeyBindings,
    filters: dict[str, Any],
    finish_exit: Callable[..., None],
) -> None:
    confirming_exit = filters["confirming_exit"]
    shutting_down = filters["shutting_down"]

    def _cancel_exit() -> None:
        screen._confirm_exit_count = None
        screen._confirm_exit_forced = False
        screen.notice = "已取消離開"
        screen.app.invalidate()

    @kb.add("y", filter=confirming_exit & ~shutting_down, eager=True)
    @kb.add("Y", filter=confirming_exit & ~shutting_down, eager=True)
    def _confirm_exit_yes(event):
        finish_exit(forced=screen._confirm_exit_forced)

    @kb.add("c-c", filter=confirming_exit & ~shutting_down, eager=True)
    def _confirm_exit_ctrl_c(event):
        finish_exit(forced=True)

    for cancel_key in ("escape", "enter", "c-d", "up", "down", "left", "right",
                       "tab", "s-tab", "pageup", "pagedown", "c-home", "c-end",
                       "backspace", "delete", "c-o", "c-t", "c-l", "c-b", ACTIVITY_VIEWER_KEY, "f2", "f3", "f4"):
        keys = cancel_key if isinstance(cancel_key, tuple) else (cancel_key,)

        @kb.add(*keys, filter=confirming_exit & ~shutting_down, eager=True)
        def _confirm_exit_cancel(event):
            _cancel_exit()

    @kb.add("<any>", filter=confirming_exit & ~shutting_down)
    def _confirm_exit_other(event):
        data = event.data or ""
        if len(data) == 1 and data.lower() == "y":
            _confirm_exit_yes(event)
        else:
            _cancel_exit()


def ensure_form_bindings(screen: FullScreen) -> None:
    """第一次開表單才加：ask_form 會載入 rich，第一個畫面不需要它。"""
    if screen._form_bound:
        return
    from ..ask_form import add_form_bindings
    add_form_bindings(screen._kb, lambda: screen.form, screen._after_form_key,
                      filter=Condition(lambda: screen.form is not None), held=screen._form_held)
    screen._form_bound = True


def ensure_panel_bindings(screen: FullScreen) -> None:
    """同一個鍵後加的優先。
    KeyBindings.add 會讓 prompt_toolkit 的合併快取失效，應用程式已經在跑也看得到新綁定。"""
    if screen._panel_bound:
        return
    from ..panel import add_panel_bindings
    add_panel_bindings(screen._kb, lambda: screen.panel, lambda event: screen._close_panel(),
                       filter=Condition(lambda: screen.panel is not None),
                       on_edit_change=lambda event, editing: screen._focus_panel(editing))
    screen._panel_bound = True
