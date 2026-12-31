"""MCP elicitation request parsing, schema validation, and AskUser callback bridging."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse

from penna.tools.ask_user import MAX_HEADER_CHARS, MAX_OPTIONS, MAX_QUESTIONS
from penna.utils import events as ev

ElicitationAction = Literal["accept", "decline", "cancel"]
ElicitationMode = Literal["form", "url"]
_VALID_URL_SCHEMES = frozenset({"http", "https"})
_BOOL_TRUE = frozenset({"yes", "true", "1", "on"})
_BOOL_FALSE = frozenset({"no", "false", "0", "off"})


@dataclass(frozen=True)
class ElicitationRequest:
    """Parsed MCP `elicitation/create` request (form or URL mode)."""

    mode: ElicitationMode
    message: str
    requested_schema: dict[str, object] | None = None
    url: str | None = None
    elicitation_id: str | None = None


@dataclass(frozen=True)
class ElicitationResult:
    """Result returned to the MCP server for an `elicitation/create` request.

    Form content values are redacted in `__repr__` so secrets entered by the
    user never leak into logs, tracebacks, or model-facing diagnostics.
    """

    action: ElicitationAction
    content: dict[str, object] | None = None

    def __repr__(self) -> str:
        if self.content is None:
            return f"ElicitationResult(action={self.action!r}, content=None)"
        keys = ", ".join(sorted(self.content))
        return f"ElicitationResult(action={self.action!r}, content={{keys: [{keys}]}})"

    def to_rpc_result(self) -> dict[str, object]:
        payload: dict[str, object] = {"action": self.action}
        if self.action == "accept" and self.content is not None:
            payload["content"] = self.content
        return payload


ElicitationHandler = Callable[[ElicitationRequest], Awaitable[ElicitationResult]]
AskUserCallback = Callable[[ev.UserQuestion], Awaitable[Sequence[ev.QuestionAnswer]]]


def _validate_elicitation_url(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("elicitation url mode requires a non-empty url")
    url = raw.strip()
    if any(ch in url for ch in ("\r", "\n", "\x00")):
        raise ValueError("elicitation url contains control characters")
    parsed = urlparse(url)
    if parsed.scheme.lower() not in _VALID_URL_SCHEMES or not parsed.netloc:
        raise ValueError(f"elicitation url must use http or https scheme, got {parsed.scheme!r}")
    return url


def _required_fields(schema: Mapping[str, object]) -> set[str]:
    raw_req = schema.get("required")
    if not isinstance(raw_req, (list, tuple, set, frozenset)):
        return set()
    return {str(item) for item in raw_req}


def parse_elicitation_request(params: Mapping[str, object]) -> ElicitationRequest:
    if not isinstance(params, Mapping):
        raise ValueError("elicitation/create params must be an object")
    raw_mode = params.get("mode", "form")
    if raw_mode not in ("form", "url"):
        raise ValueError(f"unsupported elicitation mode {raw_mode!r}")
    message = str(params.get("message") or "").strip()
    if not message:
        raise ValueError("elicitation/create requires a non-empty message")
    elicitation_id = params.get("elicitationId")
    eid = str(elicitation_id) if isinstance(elicitation_id, str) and elicitation_id.strip() else None

    if raw_mode == "url":
        return ElicitationRequest(
            mode="url",
            message=message,
            url=_validate_elicitation_url(params.get("url")),
            elicitation_id=eid,
        )

    raw_schema = params.get("requestedSchema")
    if raw_schema is None:
        schema: dict[str, object] = {"type": "object", "properties": {}}
    elif isinstance(raw_schema, Mapping) and raw_schema.get("type", "object") == "object":
        schema = {str(k): v for k, v in raw_schema.items()}
    else:
        raise ValueError("elicitation form mode requires requestedSchema of type 'object'")
    return ElicitationRequest(
        mode="form",
        message=message,
        requested_schema=schema,
        elicitation_id=eid,
    )


def _unique_header(name: str, used: set[str]) -> str:
    base = (name.strip() or "field")[:MAX_HEADER_CHARS]
    if base not in used:
        used.add(base)
        return base
    for idx in range(2, 100):
        suffix = f"~{idx}"
        candidate = f"{base[: MAX_HEADER_CHARS - len(suffix)]}{suffix}"
        if candidate not in used:
            used.add(candidate)
            return candidate
    raise ValueError(f"cannot generate unique header for elicitation field {name!r}")


def _field_options(prop: Mapping[str, object]) -> list[ev.QuestionOption]:
    if prop.get("type") == "boolean":
        return [ev.QuestionOption(label="Yes"), ev.QuestionOption(label="No")]
    enum_vals = prop.get("enum")
    if isinstance(enum_vals, list) and 1 <= len(enum_vals) <= MAX_OPTIONS:
        raw_names = prop.get("enumNames")
        names = raw_names if isinstance(raw_names, list) and len(raw_names) == len(enum_vals) else enum_vals
        return [ev.QuestionOption(label=str(lbl)) for lbl in names]
    return []


def _field_prompt(server_message: str, name: str, prop: Mapping[str, object], *, is_required: bool) -> str:
    label = str(prop.get("title") or name).strip()
    desc = str(prop.get("description") or "").strip()
    ptype = str(prop.get("type") or "string")
    req_tag = "required" if is_required else "optional"
    details = [f"{label} ({ptype}, {req_tag})"]
    if desc:
        details.append(desc)
    fmt = prop.get("format")
    if isinstance(fmt, str) and fmt.strip():
        details.append(f"format: {fmt.strip()}")
    enum_vals = prop.get("enum")
    if isinstance(enum_vals, list) and len(enum_vals) > MAX_OPTIONS:
        details.append("choices: " + ", ".join(str(v) for v in enum_vals))
    prefix = f"{server_message}\n" if server_message else ""
    return prefix + " — ".join(details)


def build_elicitation_questions(req: ElicitationRequest) -> tuple[list[ev.Question], list[str]]:
    """Build `AskUser` questions and parallel field keys for an `ElicitationRequest`."""
    if req.mode == "url":
        prompt = f"{req.message}\nURL: {req.url}"
        q = ev.Question(
            header="Confirm URL",
            question=prompt,
            options=[
                ev.QuestionOption(label="Accept", description="Open or confirm the external URL"),
                ev.QuestionOption(label="Decline", description="Decline this request"),
                ev.QuestionOption(label="Cancel", description="Cancel the operation"),
            ],
        )
        return [q], []

    schema = req.requested_schema or {}
    props = schema.get("properties")
    if not isinstance(props, dict) or not props:
        q = ev.Question(
            header="Confirm",
            question=req.message,
            options=[
                ev.QuestionOption(label="Accept"),
                ev.QuestionOption(label="Decline"),
                ev.QuestionOption(label="Cancel"),
            ],
        )
        return [q], []

    required = _required_fields(schema)
    used_headers: set[str] = set()
    questions: list[ev.Question] = []
    field_names: list[str] = []
    for name, raw_prop in props.items():
        prop: dict[str, object] = {str(k): v for k, v in raw_prop.items()} if isinstance(raw_prop, Mapping) else {}
        field_key = str(name)
        header = _unique_header(field_key, used_headers)
        questions.append(ev.Question(
            header=header,
            question=_field_prompt(req.message, field_key, prop, is_required=field_key in required),
            options=_field_options(prop),
        ))
        field_names.append(field_key)
    return questions, field_names


def _raw_answer_value(answer: ev.QuestionAnswer | None) -> str | None:
    if answer is None or answer.skipped:
        return None
    if answer.selected:
        return str(answer.selected[0]).strip()
    if answer.text is not None and answer.text.strip():
        return answer.text.strip()
    return None


def _coerce_enum(raw: str, prop: Mapping[str, object]) -> object:
    enum_vals = prop.get("enum")
    if not isinstance(enum_vals, list):
        return raw
    raw_names = prop.get("enumNames")
    if isinstance(raw_names, list) and len(raw_names) == len(enum_vals):
        for val, lbl in zip(enum_vals, raw_names):
            if str(lbl) == raw:
                return val
    for val in enum_vals:
        if str(val) == raw:
            return val
    raise ValueError(f"value must be one of {enum_vals!r}")


def _coerce_field_value(raw: str, prop: Mapping[str, object]) -> object:
    ptype = prop.get("type", "string")
    if ptype == "boolean":
        low = raw.lower()
        if low in _BOOL_TRUE:
            return True
        if low in _BOOL_FALSE:
            return False
        raise ValueError("expected boolean (yes/no/true/false)")
    if ptype == "integer":
        return int(raw)
    if ptype == "number":
        return float(raw)
    if isinstance(prop.get("enum"), list):
        return _coerce_enum(raw, prop)
    return raw


def _answers_to_url_result(answers: Sequence[ev.QuestionAnswer]) -> ElicitationResult:
    raw = _raw_answer_value(answers[0] if answers else None)
    if raw is None:
        return ElicitationResult(action="cancel")
    low = raw.lower()
    if low in ("accept", "yes", "ok", "confirm"):
        return ElicitationResult(action="accept")
    if low in ("decline", "no", "reject"):
        return ElicitationResult(action="decline")
    return ElicitationResult(action="cancel")


def _answers_to_form_result(
    req: ElicitationRequest,
    field_names: list[str],
    answers: Sequence[ev.QuestionAnswer],
) -> ElicitationResult:
    if not field_names:
        res = _answers_to_url_result(answers)
        return ElicitationResult(action=res.action, content={} if res.action == "accept" else None)

    schema = req.requested_schema or {}
    raw_props = schema.get("properties")
    props: dict[str, object] = {str(k): v for k, v in raw_props.items()} if isinstance(raw_props, Mapping) else {}
    required = _required_fields(schema)
    content: dict[str, object] = {}
    any_provided = False
    missing_required = False

    for idx, field_name in enumerate(field_names):
        answer = answers[idx] if idx < len(answers) else None
        raw = _raw_answer_value(answer)
        if raw is None:
            if field_name in required:
                missing_required = True
            continue
        any_provided = True
        raw_prop = props.get(field_name)
        prop: dict[str, object] = {str(k): v for k, v in raw_prop.items()} if isinstance(raw_prop, Mapping) else {}
        try:
            content[field_name] = _coerce_field_value(raw, prop)
        except ValueError:
            return ElicitationResult(action="decline")

    if not any_provided:
        return ElicitationResult(action="cancel")
    if missing_required:
        return ElicitationResult(action="decline")
    return ElicitationResult(action="accept", content=content)


def make_ask_user_elicitation_handler(
    ask_user: AskUserCallback,
    *,
    tool_call_id: str = "mcp-elicitation",
) -> ElicitationHandler:
    """Bridge MCP `elicitation/create` requests through Penna's `AskUser` callback.

    Collected values are returned directly to the MCP client and are never
    inserted into LLM conversation history.
    """

    async def handle(req: ElicitationRequest) -> ElicitationResult:
        questions, field_names = build_elicitation_questions(req)
        collected: list[ev.QuestionAnswer] = []
        for start in range(0, len(questions), MAX_QUESTIONS):
            chunk = questions[start : start + MAX_QUESTIONS]
            event = ev.UserQuestion(tool_call_id=tool_call_id, questions=chunk)
            batch_answers = list(await ask_user(event))
            if not batch_answers or all(a.skipped for a in batch_answers):
                return ElicitationResult(action="cancel")
            collected.extend(batch_answers)
        if req.mode == "url":
            return _answers_to_url_result(collected)
        return _answers_to_form_result(req, field_names, collected)

    return handle


async def handle_elicitation_create(
    params: Mapping[str, object],
    *,
    handler: ElicitationHandler | None = None,
    ask_user: AskUserCallback | None = None,
    tool_call_id: str = "mcp-elicitation",
) -> dict[str, object]:
    """Validate and execute an MCP `elicitation/create` request."""
    req = parse_elicitation_request(params)
    active = handler
    if active is None and ask_user is not None:
        active = make_ask_user_elicitation_handler(ask_user, tool_call_id=tool_call_id)
    if active is None:
        return ElicitationResult(action="cancel").to_rpc_result()
    result = await active(req)
    return result.to_rpc_result()
