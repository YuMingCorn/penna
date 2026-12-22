"""test_fullscreen_startup.py 的子行程：在 cli.app 被匯入的那一刻把 build() 換成直接 SystemExit，再跑真的 penna。

build() 丟出 SystemExit 的原因有很多種（找不到對話存檔、設定錯誤…），這裡不去弄壞真的設定，
而是用匯入掛鉤換掉 build()：SystemExit 仍然是在全螢幕已經開著、cli.app 剛匯入的時候，從 build() 丟出來的。
"""

from __future__ import annotations

import sys

MESSAGE = "啟動失敗：測試用的假錯誤\n所以 penna 不啟動。"


class _Finder:
    def find_spec(self, name, path=None, target=None):
        if name != "penna.cli.app":
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(name, path, target)
            if spec is not None:
                break
        else:
            return None
        original = spec.loader.exec_module

        def exec_module(module, _original=original):
            _original(module)

            def build(args, console, *_args, **_kwargs):
                raise SystemExit(MESSAGE)

            module.build = build

        spec.loader.exec_module = exec_module
        return spec


sys.meta_path.insert(0, _Finder())

from penna.cli import main  # noqa: E402

main()
