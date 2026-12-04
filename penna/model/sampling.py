"""取樣參數：一個不可變的值，依「全域 < 節點 < 角色」疊加後放進 chat completions 請求。

未設定一律是 None，不會送出；0 是合法值（seed 0、penalty 0）。OpenAI 標準欄位、llama.cpp / vLLM
自訂的 top_k、min_p、repetition_penalty 與使用者 extra_body 的各鍵，全部攤平放進請求 JSON。
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any, Mapping

from ..context.config import CONFIG_SPECS

STANDARD_FIELDS = ("temperature", "top_p", "presence_penalty", "max_tokens", "seed")
SERVER_FIELDS = ("top_k", "min_p", "repetition_penalty")
SAMPLING_KEYS = STANDARD_FIELDS + SERVER_FIELDS + ("extra_body",)


@dataclass(frozen=True)
class Sampling:
    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    presence_penalty: float | None = None
    repetition_penalty: float | None = None
    max_tokens: int | None = None
    seed: int | None = None
    extra_body: Mapping[str, Any] | None = None

    def over(self, base: "Sampling") -> "Sampling":
        """這組設定疊在 base 上：有設定的欄位勝出，extra_body 逐鍵合併。"""
        merged = {f.name: getattr(base, f.name) if getattr(self, f.name) is None else getattr(self, f.name)
                  for f in fields(self)}
        merged["extra_body"] = {**(base.extra_body or {}), **(self.extra_body or {})} or None   # {} 等於沒設
        return Sampling(**merged)

    def request_body(self) -> dict[str, Any]:
        """放進請求 JSON 的欄位：標準欄位、伺服器自訂欄位，最後是 extra_body（同名時它勝出）。"""
        body = {k: getattr(self, k) for k in STANDARD_FIELDS + SERVER_FIELDS if getattr(self, k) is not None}
        return {**body, **(self.extra_body or {})}

    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self) if getattr(self, f.name) is not None}

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "Sampling":
        """從節點或角色設定物件取出取樣欄位（其他鍵略過），用 /config 同一套規則驗證；不合法丟 ValueError。"""
        return cls(**{k: CONFIG_SPECS[k].coerce(data[k]) for k in SAMPLING_KEYS if k in data})

    @classmethod
    def from_config(cls, cfg: Any) -> "Sampling":
        """全域取樣設定（不含 temperature：它由各節點自己的 temperature 決定）。"""
        return cls(**{k: getattr(cfg, k, None) for k in SAMPLING_KEYS if k != "temperature"})
