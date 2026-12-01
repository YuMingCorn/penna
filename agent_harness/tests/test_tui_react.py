"""Tests for Layer 3: React Reconciler, Hooks, Keyed Diffing, and Subtree Blit Caching."""

from __future__ import annotations

from agent_harness.tui.components import Box, Text
from agent_harness.tui.react import (
    App,
    Component,
    Renderer,
    h,
    useCallback,
    useEffect,
    useMemo,
    useRef,
    useState,
)
from agent_harness.tui.term import KeyEvent


class TestHooksAndReconciler:
    def test_use_state_ref_memo_callback_and_effect_cleanup(self) -> None:
        effect_log: list[str] = []
        memo_runs = 0
        setter_holder: list[object] = []
        ref_holder: list[object] = []
        cb_holder: list[object] = []

        def Counter(props: dict) -> object:
            nonlocal memo_runs
            count, set_count = useState(0)
            setter_holder.clear()
            setter_holder.append(set_count)

            ref = useRef(0)
            ref.current += 1
            ref_holder.clear()
            ref_holder.append(ref)

            def compute_double() -> int:
                nonlocal memo_runs
                memo_runs += 1
                return count * 2

            doubled = useMemo(compute_double, [count])
            cb = useCallback(lambda: count, [count])
            cb_holder.append(cb)

            def effect() -> object:
                effect_log.append(f"mount:{count}")
                return lambda: effect_log.append(f"cleanup:{count}")

            useEffect(effect, [count])
            return h(Text, {"text": f"c={count} d={doubled}"})

        renderer = Renderer(width=30, height=3)
        renderer.mount(h(Counter))
        assert "c=0 d=0" in renderer.to_plain_text()
        assert effect_log == ["mount:0"]
        assert memo_runs == 1
        assert ref_holder[0].current == 1  # type: ignore[attr-defined]

        # Re-render with unchanged state skips hook re-execution
        renderer.render()
        assert memo_runs == 1
        assert effect_log == ["mount:0"]

        # Update state via setter -> runs cleanup:0 then mount:1
        setter_holder[0](lambda prev: prev + 1)  # type: ignore[operator]
        renderer.render()
        assert "c=1 d=2" in renderer.to_plain_text()
        assert effect_log == ["mount:0", "cleanup:0", "mount:1"]
        assert memo_runs == 2
        assert cb_holder[-1]() == 1  # type: ignore[operator]

        # Unmount triggers final cleanup
        renderer.unmount()
        assert effect_log == ["mount:0", "cleanup:0", "mount:1", "cleanup:1"]

    def test_class_component_set_state(self) -> None:
        inst_holder: list[Panel] = []

        class Panel(Component):
            def __init__(self, props: dict | None = None) -> None:
                super().__init__(props)
                self.state = {"label": "init"}
                inst_holder.append(self)

            def render(self) -> object:
                return h(Text, {"text": f"Label: {self.state['label']}"})

        renderer = Renderer(width=30, height=2)
        renderer.mount(h(Panel))
        assert "Label: init" in renderer.to_plain_text()

        inst_holder[0].set_state({"label": "updated"})
        renderer.render()
        assert "Label: updated" in renderer.to_plain_text()

    def test_keyed_reconciliation_preserves_state_on_reorder(self) -> None:
        setters: dict[str, object] = {}

        def Row(props: dict) -> object:
            name = props["name"]
            val, set_val = useState(props["initial"])
            setters[name] = set_val
            return h(Text, {"text": f"{name}:{val}"})

        def ListApp(props: dict) -> object:
            order = props["order"]
            return h(
                Box,
                {"direction": "column"},
                *[h(Row, {"key": k, "name": k, "initial": k.upper()}) for k in order],
            )

        renderer = Renderer(width=20, height=4)
        renderer.mount(h(ListApp, {"order": ["a", "b"]}))
        assert "a:A" in renderer.to_plain_text()
        assert "b:B" in renderer.to_plain_text()

        # Mutate state of "a", then reorder ["b", "a"] -> "a" must keep its mutated state!
        setters["a"]("CUSTOM")  # type: ignore[operator]
        renderer.render(h(ListApp, {"order": ["b", "a"]}))
        lines = [ln.strip() for ln in renderer.to_plain_text().splitlines() if ln.strip()]
        assert lines == ["b:B", "a:CUSTOM"]

    def test_subtree_blit_caching_skips_repaint_of_unchanged_sibling(self) -> None:
        set_right: list[object] = []

        def LeftStatic(props: dict) -> object:
            return h(Box, {"width": 15, "height": 3, "border": "single"}, h(Text, {"text": "STATIC"}))

        def RightDynamic(props: dict) -> object:
            n, set_n = useState(0)
            set_right.clear()
            set_right.append(set_n)
            return h(Box, {"width": 15, "height": 3, "border": "single"}, h(Text, {"text": f"N={n}"}))

        def Root(props: dict) -> object:
            return h(Box, {"direction": "row"}, h(LeftStatic), h(RightDynamic))

        renderer = Renderer(width=32, height=4)
        renderer.mount(h(Root))
        assert renderer.root_fiber is not None
        row_box = renderer.root_fiber.children[0]
        left_box = row_box.children[0].children[0]
        right_box = row_box.children[1].children[0]

        assert left_box.paint_count == 1
        assert left_box.blit_count == 0
        assert right_box.paint_count == 1

        # Update ONLY RightDynamic -> LeftStatic must blit from cache without re-painting!
        set_right[0](42)  # type: ignore[operator]
        ansi = renderer.render()
        assert "N=42" in renderer.to_plain_text()
        assert "STATIC" in renderer.to_plain_text()
        assert left_box.paint_count == 1
        assert left_box.blit_count == 1
        assert right_box.paint_count == 2
        assert ansi  # diff emitted ANSI for changed region

    def test_app_key_dispatch_and_ctrl_c_stop(self) -> None:
        set_text: list[object] = []

        def Demo(props: dict) -> object:
            txt, set_txt = useState("ready")
            set_text.clear()
            set_text.append(set_txt)
            return h(Text, {"text": txt})

        def on_key(ev: KeyEvent) -> None:
            if ev.char:
                set_text[0](f"key:{ev.char}")  # type: ignore[operator]

        app = App(Demo, width=20, height=2, on_key=on_key)
        app.start()
        assert app.running is True
        assert "ready" in app.renderer.to_plain_text()

        app.dispatch_key(KeyEvent(key="x", char="x"))
        assert "key:x" in app.renderer.to_plain_text()

        app.dispatch_key(KeyEvent(key="c", ctrl=True))
        assert app.running is False
        app.stop()
