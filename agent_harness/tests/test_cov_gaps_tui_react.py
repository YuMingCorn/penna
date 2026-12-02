"""Coverage-gap tests for tui.react: hooks, reconciliation, Renderer and App lifecycle."""

from __future__ import annotations

import pytest

from agent_harness.tui.components import Box, Text
from agent_harness.tui.layout import Rect
from agent_harness.tui.react import (
    App,
    Component,
    Element,
    Fiber,
    HostComponent,
    Renderer,
    h,
    useCallback,
    useEffect,
    useMemo,
    useRef,
    useState,
)
from agent_harness.tui.term import KeyEvent


# ---------- h() and HostComponent ----------


def test_h_flattens_nested_children_and_drops_booleans_and_none():
    el = h(Box, None, [h(Text, {"text": "a"}), [h(Text, {"text": "b"})]], None, False, True)
    assert [c.props["text"] for c in el.children] == ["a", "b"]


def test_h_accepts_children_prop_as_list_or_single_value():
    many = h(Box, {"children": [h(Text, {"text": "x"}), None]})
    assert len(many.children) == 1
    single = h(Box, {"children": h(Text, {"text": "y"})})
    assert single.children[0].props["text"] == "y"
    assert "children" not in single.props


def test_h_extracts_key_from_props():
    el = h(Text, {"key": "k1", "text": "t"})
    assert el.key == "k1"
    assert "key" not in el.props


def test_host_component_call_builds_element_and_has_readable_repr():
    host = HostComponent("Widget")
    el = host("child", key="a", x=1)
    assert isinstance(el, Element)
    assert el.type is host and el.key == "a" and el.props == {"x": 1}
    assert el.children == ("child",)
    assert repr(host) == "<HostComponent Widget>"


def test_default_host_component_paints_its_children_through_default_paint():
    plain = HostComponent("Plain")
    r = Renderer(width=6, height=2)
    r.mount(h(plain, None, h(Text, {"text": "hey"})))
    assert r.to_plain_text().splitlines()[0].startswith("hey")


def test_non_element_children_of_host_are_ignored_when_reconciling():
    r = Renderer(width=6, height=1)
    r.mount(h(Box, None, "stray text", h(Text, {"text": "ok"})))
    assert r.to_plain_text().startswith("ok")


# ---------- hooks outside render / basic hook semantics ----------


@pytest.mark.parametrize("hook", [useState, useRef, useMemo, useEffect])
def test_hooks_outside_component_render_raise(hook):
    args = {
        useState: (1,),
        useRef: (),
        useMemo: (lambda: 1,),
        useEffect: (lambda: None,),
    }[hook]
    with pytest.raises(RuntimeError, match="may only be called inside"):
        hook(*args)


def test_use_state_lazy_initial_updater_function_and_noop_set():
    handles = {}
    renders = []

    def Counter(props):
        value, set_value = useState(lambda: 10)
        handles["set"] = set_value
        renders.append(value)
        return h(Text, {"text": f"v={value}"})

    r = Renderer(width=10, height=1)
    r.mount(h(Counter))
    assert r.to_plain_text().startswith("v=10")
    handles["set"](10)  # same value: nothing to re-render
    assert r._needs_render is False
    handles["set"](lambda cur: cur + 5)
    r.render()
    assert r.to_plain_text().startswith("v=15")
    assert renders == [10, 15]


def test_use_ref_persists_and_use_memo_recomputes_only_when_deps_change():
    calls = []
    refs = []
    handles = {}

    def Comp(props):
        ref = useRef("init")
        refs.append(ref)
        val = useMemo(lambda: calls.append(1) or len(calls), [props.get("dep")])
        always = useMemo(lambda: calls.append(2) or "x")  # deps=None -> recompute every render
        cb = useCallback(lambda: "cb", [])
        handles["cb"] = cb
        _, force = useState(0)
        handles["force"] = force
        return h(Text, {"text": f"{val}{always}"})

    r = Renderer(width=10, height=1)
    r.mount(h(Comp, {"dep": 1}))
    handles["force"](1)
    r.render()
    assert refs[0] is refs[1]
    assert calls.count(1) == 1  # memoized across re-render
    assert calls.count(2) == 2  # no deps -> recomputed
    r.render(h(Comp, {"dep": 2}))
    assert calls.count(1) == 2
    assert handles["cb"]() == "cb"


def test_use_effect_runs_after_commit_and_cleans_up_on_change_and_unmount():
    log = []

    def Comp(props):
        dep = props.get("dep")

        def effect():
            log.append(f"run{dep}")
            return lambda: log.append(f"clean{dep}")

        useEffect(effect, [dep])
        useEffect(lambda: log.append("no-cleanup-returned"))  # returns None, runs every render
        return h(Text, {"text": "e"})

    r = Renderer(width=4, height=1)
    r.mount(h(Comp, {"dep": 1}))
    assert log == ["run1", "no-cleanup-returned"]
    r.render(h(Comp, {"dep": 1}))  # identical props -> nothing re-runs
    assert log == ["run1", "no-cleanup-returned"]
    r.render(h(Comp, {"dep": 2}))
    assert log == ["run1", "no-cleanup-returned", "clean1", "run2", "no-cleanup-returned"]
    r.unmount()
    assert log[-1] == "clean2"
    r.unmount()  # second unmount is a harmless no-op


# ---------- class components ----------


def test_class_component_set_state_variants_and_default_render():
    class Counter(Component):
        def render(self):
            return h(Text, {"text": f"n={self.state.get('n', 0)}"})

    holder = {}

    class Capturing(Counter):
        def __init__(self, props=None):
            super().__init__(props)
            holder["inst"] = self

    r = Renderer(width=8, height=1)
    r.mount(h(Capturing))
    inst = holder["inst"]
    assert r.to_plain_text().startswith("n=0")
    inst.set_state({})  # empty patch: no re-render
    assert r._needs_render is False
    inst.set_state({"n": 0})  # new key (even if equal to default) -> state changed
    r.render()
    inst.set_state(lambda s: {"n": s["n"] + 3})
    r.render()
    assert r.to_plain_text().startswith("n=3")
    inst.set_state({"n": 3})  # unchanged -> no invalidate
    assert r._needs_render is False
    assert Component().render() is None


def test_class_component_receives_children_prop():
    seen = {}

    class Holder(Component):
        def render(self):
            seen["children"] = self.props.get("children")
            return h(Text, {"text": "ok"})

    Renderer(width=4, height=1).mount(h(Holder, None, h(Text, {"text": "inner"})))
    assert len(seen["children"]) == 1


def test_function_component_receives_children_prop():
    seen = {}

    def Wrap(props):
        seen["kids"] = props["children"]
        return h(Box, None, *props["children"])

    r = Renderer(width=6, height=1)
    r.mount(h(Wrap, None, h(Text, {"text": "kid"})))
    assert r.to_plain_text().startswith("kid")
    assert len(seen["kids"]) == 1


def test_unsupported_element_type_raises_type_error():
    with pytest.raises(TypeError, match="Unsupported element type"):
        Renderer(width=4, height=1).mount(h("div"))


# ---------- reconciliation ----------


def test_keyed_children_keep_state_across_reorder_and_unmount_when_removed():
    mounts = []
    cleaned = []

    def Item(props):
        useMemo(lambda: mounts.append(props["label"]), [])
        useEffect(lambda: (lambda: cleaned.append(props["label"])), [])
        return h(Text, {"text": props["label"]})

    def List(props):
        return h(Box, None, *[h(Item, {"label": k, "key": k}) for k in props["keys"]])

    r = Renderer(width=4, height=3)
    r.mount(h(List, {"keys": ["a", "b", "c"]}))
    r.render(h(List, {"keys": ["c", "a", "b"]}))
    assert mounts == ["a", "b", "c"]  # no remount on reorder
    assert r.to_plain_text().splitlines()[:3] == ["c   ", "a   ", "b   "]
    r.render(h(List, {"keys": ["c", "b"]}))
    assert cleaned == ["a"]


def test_changed_type_under_same_key_or_position_remounts():
    cleaned = []

    def A(props):
        useEffect(lambda: (lambda: cleaned.append("A")), [])
        return h(Text, {"text": "A"})

    def B(props):
        return h(Text, {"text": "B"})

    def Root(props):
        kind = A if props["kind"] == "a" else B
        return h(Box, None, h(kind, {"key": "same"}), h(kind))

    r = Renderer(width=3, height=2)
    r.mount(h(Root, {"kind": "a"}))
    r.render(h(Root, {"kind": "b"}))
    assert cleaned == ["A", "A"]
    assert r.to_plain_text().splitlines()[:2] == ["B  ", "B  "]


def test_unkeyed_children_skip_over_mismatched_old_types():
    def Root(props):
        kids = [h(Text, {"text": "t"})] if props["only_text"] else [h(Box), h(Text, {"text": "t"})]
        return h(Box, None, *kids)

    r = Renderer(width=3, height=2)
    r.mount(h(Root, {"only_text": False}))
    r.render(h(Root, {"only_text": True}))
    assert r.to_plain_text().splitlines()[0].startswith("t")


def test_fiber_rect_falls_back_to_first_child_or_zero_rect():
    empty = Fiber(Element(type=lambda p: None))
    assert empty.rect == Rect(0, 0, 0, 0)
    parent = Fiber(Element(type=lambda p: None))
    r = Renderer(width=5, height=1)
    r.mount(h(Text, {"text": "z"}))
    parent.children.append(r.root_fiber)
    assert parent.rect == r.root_fiber.rect


def test_freeze_makes_element_props_comparable_so_equal_trees_blit_from_cache():
    r = Renderer(width=8, height=2)
    tree = lambda: h(Box, {"style": {"a": [1, 2]}}, h(Text, {"text": "same"}))  # noqa: E731
    r.mount(tree())
    r.render(tree())
    first = r.root_fiber
    assert first.paint_count == 1
    assert first.blit_count >= 1


# ---------- Renderer lifecycle ----------


def test_render_without_root_returns_empty_and_resize_without_root_too():
    r = Renderer(width=4, height=2)
    assert r.render() == ""
    assert r.resize(10, 5) == ""
    assert (r.width, r.height) == (10, 5)


def test_component_returning_nothing_renders_blank_frame():
    r = Renderer(width=3, height=1)
    r.mount(h(lambda props: None))
    assert r.to_plain_text() == "   "


def test_resize_rerenders_at_new_size():
    r = Renderer(width=4, height=1)
    r.mount(h(Text, {"text": "abcdefgh"}))
    out = r.resize(8, 1)
    assert out != ""
    assert r.to_plain_text() == "abcdefgh"


def test_mount_again_unmounts_previous_tree():
    cleaned = []

    def Comp(props):
        useEffect(lambda: (lambda: cleaned.append("x")), [])
        return h(Text, {"text": "c"})

    r = Renderer(width=2, height=1)
    r.mount(h(Comp))
    r.mount(h(Text, {"text": "n"}))
    assert cleaned == ["x"]
    assert r.to_plain_text().startswith("n")


def test_render_with_new_root_type_remounts_and_same_props_do_not_repaint():
    r = Renderer(width=4, height=1)
    r.mount(h(Text, {"text": "one"}))
    r.render(h(Box, None, h(Text, {"text": "two"})))
    assert r.to_plain_text().startswith("two")
    assert r.render(h(Box, None, h(Text, {"text": "two"}))) == ""  # nothing changed


# ---------- App ----------


def test_app_start_tick_key_dispatch_and_stop():
    handles = {}
    keys = []

    def Root(props):
        n, set_n = useState(0)
        handles["set"] = set_n
        return h(Text, {"text": f"n={n}"})

    def on_key(ev: KeyEvent):
        keys.append(ev.key)
        handles["set"](len(keys))

    app = App(Root, width=6, height=1, on_key=on_key)
    assert "n=0" in app.start()
    assert app.running is True
    assert app.tick() == ""  # nothing changed
    out = app.dispatch_key(KeyEvent(key="x", char="x"))
    assert "1" in out
    assert app.renderer.to_plain_text().startswith("n=1")
    app.dispatch_key(KeyEvent(key="c", ctrl=True))
    assert app.running is False
    assert keys == ["x", "c"]
    app.stop()
    assert app.renderer.root_fiber is None


def test_app_dispatch_key_without_handler_or_pending_render_returns_empty():
    app = App(lambda props: h(Text, {"text": "q"}), props={"a": 1}, width=3, height=1)
    app.start()
    assert app.dispatch_key(KeyEvent(key="d", ctrl=True)) == ""
    assert app.running is False
