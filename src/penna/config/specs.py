"""Configuration field specification and sampling parameter validation (zero deps outside penna.config)."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Literal

from .modes import normalize_mode
from .primitives import EFFORT_VALUES, FALSE_VALUES, TRUE_VALUES, normalize_base_url
from .spinner import validate_custom_frames

ConfigSpecKind = Literal["str", "int", "float", "bool", "json"]
_MIN_PARTIALLY_SHOWN_KEY_CHARS = 16
_SECRET_BODY_KEYS = ("key", "token", "secret", "password", "passwd", "auth", "authorization", "credential")


def _reject_non_finite_json(obj: Any) -> None:
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"JSON 不可包含非有限浮點數 {obj!r}")
    elif isinstance(obj, dict):
        for v in obj.values():
            _reject_non_finite_json(v)
    elif isinstance(obj, list):
        for item in obj:
            _reject_non_finite_json(item)


def _strict_json_constant(token: str) -> Any:
    raise ValueError(f"JSON 不可包含非有限常數 {token!r}")


def mask_extra_body(value: Any) -> Any:
    """extra_body 裡鍵名含密鑰字樣（api_key、token、password、auth 等）的值在畫面顯示時換成 ****。"""
    if isinstance(value, dict):
        return {k: ("****" if any(s in str(k).lower() for s in _SECRET_BODY_KEYS) else mask_extra_body(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [mask_extra_body(x) for x in value]
    return value


@dataclass(frozen=True)
class ConfigSpec:
    key: str
    kind: ConfigSpecKind
    description: str
    choices: tuple[str, ...] = ()
    min_value: float | None = None
    max_value: float | None = None
    secret: bool = False
    allow_empty: bool = True
    optional: bool = False

    def coerce(self, raw: Any) -> Any:
        if self.optional and (raw is None or (isinstance(raw, str) and not raw.strip())):
            return None
        if self.kind == "json":
            try:
                val = json.loads(raw, parse_constant=_strict_json_constant) if isinstance(raw, str) else raw
            except (json.JSONDecodeError, ValueError) as e:
                raise ValueError(f"{self.key} 需要合法 JSON 物件：{e}；收到 {raw!r}"
                                 "（Windows PowerShell 5.1 會去掉引號內的 \"，請寫成 '{\\\"mirostat\\\": 2}'）") from None
            if not isinstance(val, dict):
                raise ValueError(f"{self.key} 需要 JSON 物件，例如 {{\"mirostat\": 2}}，收到 {raw!r}")
            _reject_non_finite_json(val)
            return val
        if self.kind == "bool":
            if isinstance(raw, bool):
                return raw
            low = str(raw).strip().lower()
            if low in TRUE_VALUES:
                return True
            if low in FALSE_VALUES:
                return False
            raise ValueError(f"{self.key} 需要布林值（true/false、on/off、1/0），收到 {raw!r}")
        if self.kind in ("int", "float"):
            if isinstance(raw, bool):
                raise ValueError(f"{self.key} 需要數字，收到 {raw!r}")
            raw_str = str(raw).strip()
            if self.kind == "int":
                cleaned = raw_str.replace("_", "")
                if len(cleaned.lstrip("+-")) > 18:
                    raise ValueError(f"{self.key} 整數位數過長，收到 {raw!r}")
                try:
                    num: float = int(cleaned)
                except ValueError:
                    raise ValueError(f"{self.key} 需要整數，收到 {raw!r}") from None
            else:
                try:
                    num = float(raw_str)
                except ValueError:
                    raise ValueError(f"{self.key} 需要數字，收到 {raw!r}") from None
                if not math.isfinite(num):
                    raise ValueError(f"{self.key} 必須是有限數字，收到 {raw!r}")
            if self.min_value is not None and num < self.min_value:
                raise ValueError(f"{self.key} 不可小於 {self.min_value:g}")
            if self.max_value is not None and num > self.max_value:
                raise ValueError(f"{self.key} 不可大於 {self.max_value:g}")
            return num
        if self.key == "spinner_custom_frames":
            frames = validate_custom_frames(raw if isinstance(raw, (list, tuple)) else str(raw or ""))
            return ",".join(frames)
        val = "" if raw is None else str(raw).strip()
        if "\x00" in val:
            raise ValueError(f"{self.key} 不可包含 NUL 字元")
        if not val and not self.allow_empty:
            raise ValueError(f"{self.key} 不可為空")
        if self.key == "base_url":
            return normalize_base_url(val)
        if self.key == "permission_mode":
            return normalize_mode(val)
        if self.key == "trace_dir" and val:
            norm_td = val.replace("\\", "/")
            if ".." in norm_td.split("/"):
                raise ValueError(f"{self.key} 不可包含上層目錄穿越 '..'")
        if self.key in ("provider", "effort", "theme", "memory_recall", "thinking_display",
                        "thinking_visual", "spinner_preset"):
            val = val.lower()
        if self.choices and val not in self.choices:
            raise ValueError(f"{self.key} 必須是 {', '.join(self.choices)} 之一，收到 {val!r}")
        return val

    def format(self, value: Any) -> str:
        if self.secret:
            key = str(value or "")
            if not key or key == "local":
                return key or "(未設定)"
            return "****" if len(key) < _MIN_PARTIALLY_SHOWN_KEY_CHARS else f"{key[:3]}...{key[-4:]}"
        if self.kind == "bool":
            return "true" if value else "false"
        if value is None:
            return "(預設)" if self.optional else ""
        if self.kind == "json":
            return json.dumps(mask_extra_body(value) if self.key == "extra_body" else value, ensure_ascii=False)
        return str(value)


SAMPLING_SPECS: dict[str, ConfigSpec] = {s.key: s for s in (
    ConfigSpec("temperature", "float", "取樣溫度", min_value=0.0, max_value=2.0),
    ConfigSpec("top_p", "float", "nucleus 取樣機率門檻（留空＝伺服器預設）", min_value=0.0, max_value=1.0, optional=True),
    ConfigSpec("top_k", "int", "只從機率最高的 k 個 token 取樣（0＝停用；留空＝伺服器預設）", min_value=0, optional=True),
    ConfigSpec("min_p", "float", "相對最高機率的最小機率門檻（留空＝伺服器預設）", min_value=0.0, max_value=1.0, optional=True),
    ConfigSpec("presence_penalty", "float", "已出現 token 的懲罰（留空＝伺服器預設）", min_value=-2.0, max_value=2.0, optional=True),
    ConfigSpec("repetition_penalty", "float", "重複 token 的乘法懲罰，1＝不懲罰（留空＝伺服器預設）", min_value=0.0, max_value=10.0, optional=True),
    ConfigSpec("max_tokens", "int", "單次回覆的最大輸出 token 數（留空＝伺服器預設）", min_value=1, optional=True),
    ConfigSpec("seed", "int", "取樣亂數種子（留空＝不固定）", optional=True),
    ConfigSpec("extra_body", "json", "原樣附加到請求的伺服器參數（JSON 物件，例如 {\"mirostat\": 2}）", optional=True),
    ConfigSpec("effort", "str", "模型推論程度（none/minimal/low/medium/high/xhigh/max；留空＝模型預設，視 provider 支援而定）",
               choices=EFFORT_VALUES, optional=True),
)}
