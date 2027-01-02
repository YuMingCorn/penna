"""Model decoding parameter container, sanitization, and node setting parsers."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace

from penna.config.specs import SAMPLING_SPECS

STANDARD_FIELDS = ("temperature", "top_p", "presence_penalty", "max_tokens", "seed")
SERVER_FIELDS = ("top_k", "min_p", "repetition_penalty")
SAMPLING_KEYS = STANDARD_FIELDS + SERVER_FIELDS + ("extra_body", "effort")
RESERVED_BODY_KEYS: frozenset[str] = frozenset({
    "model",
    "messages",
    "input",
    "contents",
    "system",
    "instructions",
    "systemInstruction",
    "stream",
    "tools",
})


def _merge_extra_body(
    base: Mapping[str, object] | None,
    override: Mapping[str, object] | None,
) -> dict[str, object] | None:
    """Recursively merge nested extra_body dicts without mutating either input."""
    if not base and not override:
        return None
    merged: dict[str, object] = dict(base or {})
    for k, v in (override or {}).items():
        existing = merged.get(k)
        if isinstance(existing, Mapping) and isinstance(v, Mapping):
            merged[k] = _merge_extra_body(existing, v)
        else:
            merged[k] = v
    return merged or None


def _is_finite_json(value: object) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, Mapping):
        return all(_is_finite_json(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return all(_is_finite_json(item) for item in value)
    return True


def sanitize_extra_body(extra_body: Mapping[str, object] | None) -> dict[str, object]:
    """Return a copy of extra_body with reserved, non-finite, or out-of-range sampling keys removed."""
    if not extra_body:
        return {}
    cleaned: dict[str, object] = {}
    for k, v in extra_body.items():
        if k in RESERVED_BODY_KEYS:
            continue
        if not _is_finite_json(v):
            continue
        spec = SAMPLING_SPECS.get(k)
        if spec is not None:
            try:
                coerced = spec.coerce(v)
            except ValueError:
                continue
            if coerced is None:
                continue
            cleaned[k] = coerced
        else:
            cleaned[k] = v
    return cleaned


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
    extra_body: Mapping[str, object] | None = None
    effort: str | None = None

    def over(self, base: "Sampling") -> "Sampling":
        merged_extra = _merge_extra_body(base.extra_body, self.extra_body)
        return Sampling(
            temperature=base.temperature if self.temperature is None else self.temperature,
            top_p=base.top_p if self.top_p is None else self.top_p,
            top_k=base.top_k if self.top_k is None else self.top_k,
            min_p=base.min_p if self.min_p is None else self.min_p,
            presence_penalty=base.presence_penalty if self.presence_penalty is None else self.presence_penalty,
            repetition_penalty=base.repetition_penalty if self.repetition_penalty is None else self.repetition_penalty,
            max_tokens=base.max_tokens if self.max_tokens is None else self.max_tokens,
            seed=base.seed if self.seed is None else self.seed,
            extra_body=merged_extra,
            effort=base.effort if self.effort is None else self.effort,
        )

    def request_body(self) -> dict[str, object]:
        body: dict[str, object] = {}
        for k, v in (
            ("temperature", self.temperature),
            ("top_p", self.top_p),
            ("presence_penalty", self.presence_penalty),
            ("max_tokens", self.max_tokens),
            ("seed", self.seed),
            ("top_k", self.top_k),
            ("min_p", self.min_p),
            ("repetition_penalty", self.repetition_penalty),
        ):
            if v is not None:
                body[k] = v
        return {**body, **sanitize_extra_body(self.extra_body)}

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {}
        for k, v in (
            ("temperature", self.temperature),
            ("top_p", self.top_p),
            ("top_k", self.top_k),
            ("min_p", self.min_p),
            ("presence_penalty", self.presence_penalty),
            ("repetition_penalty", self.repetition_penalty),
            ("max_tokens", self.max_tokens),
            ("seed", self.seed),
            ("extra_body", self.extra_body),
            ("effort", self.effort),
        ):
            if v is not None:
                out[k] = v
        return out

    @classmethod
    def from_mapping(cls, data: Mapping[str, object]) -> "Sampling":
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


def _opt_mapping(v: object) -> Mapping[str, object] | None:
    return v if isinstance(v, Mapping) else None


def parse_sampling(where: str, raw: Mapping[str, object], errors: list[str]) -> Sampling:
    """Parse sampling fields from a node dict, collecting per-field validation errors without dropping siblings."""
    valid: dict[str, object] = {}
    for key in SAMPLING_KEYS:
        if key not in raw:
            continue
        try:
            valid[key] = SAMPLING_SPECS[key].coerce(raw[key])
        except ValueError as e:
            msg = f"{where}：{e}"
            if msg not in errors:
                errors.append(msg)
    return replace(Sampling.from_mapping(valid), temperature=None)


def _parse_int(raw: object) -> int | None:
    """Parse a finite non-boolean integer value, returning None on invalid input."""
    if isinstance(raw, bool) or (isinstance(raw, float) and not math.isfinite(raw)):
        return None
    if not isinstance(raw, (int, float, str, bytes, bytearray)):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        return None


def parse_limit(where: str, raw: object, errors: list[str]) -> int | None:
    """Parse a positive integer concurrency limit, rejecting booleans and non-finite values."""
    if raw in (None, ""):
        return None
    val = _parse_int(raw)
    if val is None:
        errors.append(f"{where}：max_concurrency 需要整數，收到 {raw!r}")
        return None
    return max(1, val)


def parse_timeout(where: str, raw: object, errors: list[str]) -> float | None:
    """Parse a strictly positive finite timeout in seconds."""
    if raw in (None, ""):
        return None
    if isinstance(raw, bool):
        errors.append(f"{where}：timeout_s 需要大於 0 的秒數，收到 {raw!r}")
        return None
    if not isinstance(raw, (int, float, str, bytes, bytearray)):
        value = 0.0
    else:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = 0.0
    if not math.isfinite(value) or value <= 0:
        errors.append(f"{where}：timeout_s 需要大於 0 的有限秒數，收到 {raw!r}")
        return None
    return value


def parse_context_tokens(where: str, raw: object, errors: list[str]) -> int:
    """Parse a node context window size (`0` = unset, otherwise integer >= 1024)."""
    if raw in (None, ""):
        return 0
    val = _parse_int(raw)
    if val is None:
        errors.append(f"{where}：context_tokens 需要整數，收到 {raw!r}；視為未設定")
        return 0
    if val == 0:
        return 0
    if val < 1024:
        errors.append(f"{where}：context_tokens 不可小於 1024，收到 {raw!r}；視為未設定")
        return 0
    return val


def node_temperature(raw: object, default: float, *, where: str = "", errors: list[str] | None = None) -> float:
    """節點的 temperature；非有限數字或超出 [0, 2] 範圍就記錄錯誤並退回預設值。"""
    spec = SAMPLING_SPECS["temperature"]
    safe_default = (
        float(default)
        if isinstance(default, (int, float))
        and not isinstance(default, bool)
        and math.isfinite(default)
        and 0.0 <= default <= 2.0
        else 0.0
    )
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return safe_default
    try:
        coerced = spec.coerce(raw)
    except ValueError as e:
        if errors is not None:
            msg = f"{where}：{e}" if where else str(e)
            if msg not in errors:
                errors.append(msg)
        return safe_default
    return float(coerced) if isinstance(coerced, (int, float)) and not isinstance(coerced, bool) else safe_default
