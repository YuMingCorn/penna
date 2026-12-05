"""權限模式的名稱表：只有標準函式庫，讓 `penna --help` 這類不需要權限引擎的路徑不必匯入 engine。

模式的說明（MODE_LABELS）與規則在 engine.py。
"""

MODES = ("default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto")
MODE_ALIASES = {"bypass": "bypassPermissions"}
UNPROMPTED_MODES = ("bypassPermissions", "dontAsk", "auto")
