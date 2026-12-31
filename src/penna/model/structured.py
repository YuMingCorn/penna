"""Capability-negotiated structured output contracts, dialect formatters, and pure-Python validation."""

from __future__ import annotations

import copy
import json
import math
import re
from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from penna.utils.async_ops import accepts_kwarg
from penna.utils.json_text import loads_untrusted

if TYPE_CHECKING:
    from penna.model.sampling import Sampling
    from penna.utils.events import Event


class _StreamableModel(Protocol):
    @property
    def stream(self) -> Callable[..., AsyncIterator[Event]]: ...

STRUCTURED_OUTPUT_REJECTED_KEYS: frozenset[str] = frozenset({
    "response_format",
    "json_schema",
    "format",
    "responseSchema",
    "responseMimeType",
    "text.format",
    "structured_outputs",
})

_FENCE_RX = re.compile(r"```(?:json)?\s*\n?(.*?)\n?\s*```", re.S | re.I)
_TRAILING_COMMA_RX = re.compile(r",\s*([}\]])")
_SAFE_NAME_RX = re.compile(r"[^A-Za-z0-9_-]+")
_SCHEMA_REJECT_PHRASE_RX = re.compile(
    r"deprecat|unsupported|not support|unknown|unrecogni[sz]ed|not allowed|not permitted|"
    r"extra inputs|invalid|unexpected|cannot|must be|mismatch|no longer",
    re.I,
)


def _strip_meta_schema(value: object) -> object:
    """Deep-copy a schema dict while removing top-level `$schema` metadata."""
    copied = copy.deepcopy(value)
    if isinstance(copied, dict):
        copied.pop("$schema", None)
    return copied


def sanitize_schema_name(raw: str, *, default: str = "output") -> str:
    cleaned = _SAFE_NAME_RX.sub("_", (raw or "").strip()).strip("_")
    return cleaned[:64] if cleaned else default


@dataclass(frozen=True)
class OutputSchema:
    """Typed contract for schema-constrained model outputs (ADR 0004)."""

    name: str
    schema: dict[str, object]
    strict: bool = True

    def __post_init__(self) -> None:
        cleaned_name = str(self.name or "").strip()
        if not cleaned_name:
            raise ValueError("OutputSchema.name must be a non-empty string")
        if not isinstance(self.schema, dict):
            raise ValueError(f"OutputSchema.schema must be a JSON object (dict), got {type(self.schema).__name__}")
        object.__setattr__(self, "name", cleaned_name)
        object.__setattr__(self, "schema", copy.deepcopy(self.schema))
        object.__setattr__(self, "strict", bool(self.strict))

    def to_openai_response_format(self) -> dict[str, object]:
        """OpenAI / vLLM / SGLang / llama.cpp / LM Studio Chat Completions `response_format`."""
        return {
            "type": "json_schema",
            "json_schema": {
                "name": self.name,
                "schema": copy.deepcopy(self.schema),
                "strict": self.strict,
            },
        }

    def to_ollama_format(self) -> dict[str, object]:
        """Ollama `format` parameter accepting the raw JSON schema object."""
        return copy.deepcopy(self.schema)

    def to_gemini_config(self) -> dict[str, object]:
        """Gemini `generationConfig` structured-output fields."""
        return {
            "responseMimeType": "application/json",
            "responseSchema": _strip_meta_schema(self.schema),
        }

    def to_codex_text_format(self) -> dict[str, object]:
        """OpenAI Responses API `text.format` structured-output descriptor."""
        return {
            "type": "json_schema",
            "name": self.name,
            "schema": copy.deepcopy(self.schema),
            "strict": self.strict,
        }

    def prompt_instruction(self) -> str:
        """Fallback system instruction for providers without native schema decoding (e.g. Anthropic)."""
        compact = json.dumps(self.schema, ensure_ascii=False, separators=(",", ":"))
        return (
            f"Respond with valid JSON only (no prose or markdown fences) conforming to schema "
            f"`{self.name}`:\n{compact}"
        )

    def validate(self, value: object) -> list[str]:
        """Validate a decoded Python value against this schema using core JSON Schema keywords."""
        return validate_json_schema(value, self.schema)


def load_output_schema(
    path: str | Path,
    *,
    name: str | None = None,
    strict: bool = True,
) -> OutputSchema:
    """Load and validate a JSON Schema object from disk."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Output schema file not found: {p}")
    raw = p.read_text(encoding="utf-8-sig")
    try:
        data = loads_untrusted(raw)
    except ValueError as exc:
        raise ValueError(f"Output schema file is not valid JSON ({p}): {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Output schema file must contain a JSON object ({p}), got {type(data).__name__}")
    schema_name = name if name is not None else sanitize_schema_name(p.stem, default="output")
    return OutputSchema(name=schema_name, schema=data, strict=strict)


def has_structured_rejection(rejected_params: Collection[str]) -> bool:
    """Return True if any structured-output wire key has been rejected for a model."""
    return any(key in STRUCTURED_OUTPUT_REJECTED_KEYS for key in rejected_params)


def matches_structured_rejection(message: str, param_tokens: tuple[str, ...], *, status: int) -> bool:
    """Check whether an HTTP 400/422 error message rejects one of the structured-output wire parameters."""
    if status not in (400, 422):
        return False
    text = message or ""
    low = text.lower()
    if not any(tok.lower() in low for tok in param_tokens):
        return False
    return status == 422 or bool(_SCHEMA_REJECT_PHRASE_RX.search(text))


def append_system_instruction(messages: list[dict[str, object]], instruction: str) -> list[dict[str, object]]:
    """Return a shallow copy of `messages` with `instruction` appended to the system prompt."""
    if not instruction:
        return messages
    for idx, msg in enumerate(messages):
        if msg.get("role") == "system":
            existing = msg.get("content")
            merged: str | list[object]
            if isinstance(existing, str):
                merged = f"{existing}\n\n{instruction}" if existing else instruction
            elif isinstance(existing, list):
                merged = [*existing, {"type": "text", "text": instruction}]
            else:
                merged = instruction
            return [*messages[:idx], {**msg, "content": merged}, *messages[idx + 1:]]
    return [{"role": "system", "content": instruction}, *messages]


def call_stream(
    model: _StreamableModel,
    messages: Sequence[Mapping[str, object]],
    tools: Sequence[Mapping[str, object]],
    *,
    output_schema: OutputSchema | None = None,
    sampling: Sampling | None = None,
) -> AsyncIterator[Event]:
    """Invoke `model.stream(...)`, forwarding optional kwargs only when accepted by the model."""
    kwargs: dict[str, object] = {}
    if sampling is not None and accepts_kwarg(model.stream, "sampling"):
        kwargs["sampling"] = sampling
    if output_schema is not None and accepts_kwarg(model.stream, "output_schema"):
        kwargs["output_schema"] = output_schema
    return model.stream(messages, tools, **kwargs)


def extract_structured_json(text: str) -> object:
    """Extract a JSON object or array from raw model text (handles fences, prose wrappers, trailing commas)."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("empty model reply; expected JSON")
    candidates: list[str] = [raw]
    for match in _FENCE_RX.finditer(raw):
        body = match.group(1).strip()
        if body:
            candidates.append(body)
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start, end = raw.find(open_ch), raw.rfind(close_ch)
        if start != -1 and end > start:
            candidates.append(raw[start:end + 1])
    for cand in list(candidates):
        cleaned = _TRAILING_COMMA_RX.sub(r"\1", cand)
        if cleaned != cand:
            candidates.append(cleaned)
    last_err: Exception | None = None
    for cand in candidates:
        try:
            parsed = loads_untrusted(cand)
            if isinstance(parsed, str):
                nested = loads_untrusted(parsed)
                if isinstance(nested, (dict, list)):
                    return nested
            return parsed
        except ValueError as exc:
            last_err = exc
    raise last_err or ValueError("no valid JSON found in model reply")


def _matches_type(value: object, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def _check_type(value: object, expected: object, path: str) -> list[str]:
    if isinstance(expected, str):
        return [] if _matches_type(value, expected) else [f"{path}: expected type {expected}, got {type(value).__name__}"]
    if isinstance(expected, list) and all(isinstance(t, str) for t in expected):
        if any(_matches_type(value, t) for t in expected):
            return []
        return [f"{path}: expected type in {expected}, got {type(value).__name__}"]
    return []


def _check_object(value: Mapping[object, object], schema: Mapping[object, object], path: str) -> list[str]:
    errors: list[str] = []
    required = schema.get("required")
    if isinstance(required, list):
        for key in required:
            if isinstance(key, str) and key not in value:
                errors.append(f"{path}: missing required property {key!r}")
    props = schema.get("properties")
    prop_map = props if isinstance(props, Mapping) else {}
    for key, sub_schema in prop_map.items():
        if key in value and isinstance(sub_schema, Mapping):
            errors.extend(validate_json_schema(value[key], sub_schema, path=f"{path}.{key}"))
    additional = schema.get("additionalProperties", True)
    for key, item in value.items():
        if key in prop_map:
            continue
        if additional is False:
            errors.append(f"{path}: unexpected additional property {key!r}")
        elif isinstance(additional, Mapping):
            errors.extend(validate_json_schema(item, additional, path=f"{path}.{key}"))
    return errors


def _check_array(value: list[object], schema: Mapping[object, object], path: str) -> list[str]:
    errors: list[str] = []
    min_items = schema.get("minItems")
    if isinstance(min_items, int) and not isinstance(min_items, bool) and len(value) < min_items:
        errors.append(f"{path}: expected at least {min_items} items, got {len(value)}")
    max_items = schema.get("maxItems")
    if isinstance(max_items, int) and not isinstance(max_items, bool) and len(value) > max_items:
        errors.append(f"{path}: expected at most {max_items} items, got {len(value)}")
    items_schema = schema.get("items")
    if isinstance(items_schema, Mapping):
        for idx, item in enumerate(value):
            errors.extend(validate_json_schema(item, items_schema, path=f"{path}[{idx}]"))
    return errors


def _check_string(value: str, schema: Mapping[object, object], path: str) -> list[str]:
    errors: list[str] = []
    min_len = schema.get("minLength")
    if isinstance(min_len, int) and not isinstance(min_len, bool) and len(value) < min_len:
        errors.append(f"{path}: string length {len(value)} < minLength {min_len}")
    max_len = schema.get("maxLength")
    if isinstance(max_len, int) and not isinstance(max_len, bool) and len(value) > max_len:
        errors.append(f"{path}: string length {len(value)} > maxLength {max_len}")
    pattern = schema.get("pattern")
    if isinstance(pattern, str):
        try:
            if re.search(pattern, value) is None:
                errors.append(f"{path}: string does not match pattern {pattern!r}")
        except re.error:
            pass
    return errors


def _check_number(value: int | float, schema: Mapping[object, object], path: str) -> list[str]:
    errors: list[str] = []
    minimum = schema.get("minimum")
    if isinstance(minimum, (int, float)) and not isinstance(minimum, bool) and value < minimum:
        errors.append(f"{path}: value {value} < minimum {minimum}")
    maximum = schema.get("maximum")
    if isinstance(maximum, (int, float)) and not isinstance(maximum, bool) and value > maximum:
        errors.append(f"{path}: value {value} > maximum {maximum}")
    return errors


def _json_equal(a: object, b: object) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    return bool(a == b)


def validate_json_schema(value: object, schema: object, *, path: str = "$") -> list[str]:
    """Validate `value` against core JSON Schema keywords (pure Python, zero external deps)."""
    if not isinstance(schema, Mapping):
        return []
    errors: list[str] = []
    if "const" in schema and not _json_equal(value, schema["const"]):
        errors.append(f"{path}: expected const {schema['const']!r}, got {value!r}")
    enum = schema.get("enum")
    if isinstance(enum, list) and not any(_json_equal(value, opt) for opt in enum):
        errors.append(f"{path}: value {value!r} is not in enum {enum!r}")
    if "type" in schema:
        type_errors = _check_type(value, schema["type"], path)
        if type_errors:
            return errors + type_errors
    if isinstance(value, dict):
        errors.extend(_check_object(value, schema, path))
    elif isinstance(value, list):
        errors.extend(_check_array(value, schema, path))
    elif isinstance(value, str):
        errors.extend(_check_string(value, schema, path))
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        errors.extend(_check_number(value, schema, path))
    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        for sub in all_of:
            if isinstance(sub, Mapping):
                errors.extend(validate_json_schema(value, sub, path=path))
    any_of = schema.get("anyOf")
    if isinstance(any_of, list) and any_of:
        if not any(not validate_json_schema(value, sub, path=path) for sub in any_of if isinstance(sub, Mapping)):
            errors.append(f"{path}: value did not satisfy any branch of anyOf")
    one_of = schema.get("oneOf")
    if isinstance(one_of, list) and one_of:
        matched = sum(
            1 for sub in one_of if isinstance(sub, Mapping) and not validate_json_schema(value, sub, path=path)
        )
        if matched != 1:
            errors.append(f"{path}: value matched {matched} branches of oneOf (expected exactly 1)")
    return errors


__all__ = [
    "STRUCTURED_OUTPUT_REJECTED_KEYS",
    "OutputSchema",
    "append_system_instruction",
    "call_stream",
    "extract_structured_json",
    "has_structured_rejection",
    "load_output_schema",
    "matches_structured_rejection",
    "sanitize_schema_name",
    "validate_json_schema",
]
