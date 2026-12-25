from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any

from penna.config.specs import SAMPLING_SPECS

STANDARD_FIELDS = ("temperature", "top_p", "presence_penalty", "max_tokens", "seed")
SERVER_FIELDS = ("top_k", "min_p", "repetition_penalty")
SAMPLING_KEYS = STANDARD_FIELDS + SERVER_FIELDS + ("extra_body", "effort")
RESERVED_BODY_KEYS: frozenset[str] = frozenset({
    "model",
    "messages",
    "system",
    "instructions",
    "systemInstruction",
    "stream",
    "tools",
})


def sanitize_extra_body(extra_body: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a copy of extra_body with reserved core control keys removed."""
    if not extra_body:
        return {}
    return {k: v for k, v in extra_body.items() if k not in RESERVED_BODY_KEYS}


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
    effort: str | None = None

    def over(self, base: "Sampling") -> "Sampling":
        merged = {f.name: getattr(base, f.name) if getattr(self, f.name) is None else getattr(self, f.name)
                  for f in fields(self)}
        merged["extra_body"] = {**(base.extra_body or {}), **(self.extra_body or {})} or None
        return Sampling(**merged)

    def request_body(self) -> dict[str, Any]:
        body = {k: getattr(self, k) for k in STANDARD_FIELDS + SERVER_FIELDS if getattr(self, k) is not None}
        return {**body, **sanitize_extra_body(self.extra_body)}

    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self) if getattr(self, f.name) is not None}

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "Sampling":
        """從節點或角色設定物件取出取樣欄位（其他鍵略過），用 /config 同一套規則驗證；不合法丟 ValueError。"""
        coerced = {k: SAMPLING_SPECS[k].coerce(data[k]) for k in SAMPLING_KEYS if k in data}
        return cls(
            temperature=_opt_float(coerced.get("temperature")),
            top_p=_opt_float(coerced.get("top_p")),
            top_k=_opt_int(coerced.get("top_k")),
            min_p=_opt_float(coerced.get("min_p")),
            presence_penalty=_opt_float(coerced.get("presence_penalty")),
            repetition_penalty=_opt_float(coerced.get("repetition_penalty")),
            max_tokens=_opt_int(coerced.get("max_tokens")),
            seed=_opt_int(coerced.get("seed")),
            extra_body=_opt_mapping(coerced.get("extra_body")),
            effort=_opt_str(coerced.get("effort")),
        )

    @classmethod
    def from_config(cls, cfg: object) -> "Sampling":
        return cls(
            top_p=_opt_float(getattr(cfg, "top_p", None)),
            top_k=_opt_int(getattr(cfg, "top_k", None)),
            min_p=_opt_float(getattr(cfg, "min_p", None)),
            presence_penalty=_opt_float(getattr(cfg, "presence_penalty", None)),
            repetition_penalty=_opt_float(getattr(cfg, "repetition_penalty", None)),
            max_tokens=_opt_int(getattr(cfg, "max_tokens", None)),
            seed=_opt_int(getattr(cfg, "seed", None)),
            extra_body=_opt_mapping(getattr(cfg, "extra_body", None)),
            effort=_opt_str(getattr(cfg, "effort", None)),
        )


def _opt_float(v: object) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _opt_int(v: object) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _opt_str(v: object) -> str | None:
    return v if isinstance(v, str) else None


def _opt_mapping(v: object) -> Mapping[str, Any] | None:
    return v if isinstance(v, Mapping) else None
