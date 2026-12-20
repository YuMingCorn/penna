"""Setting Sources and their one fixed order (ADR 0001).

Every setting is looked up in the same nine sources, lowest to highest:

    default < packaged .env < ~/.penna/.env < User JSON < Project JSON < project .env < Local JSON < real environment < CLI flag

A Generated Default (a User file value Penna wrote itself) ranks just below ~/.penna/.env, above the packaged .env.
`resolve` takes every value the sources supply for one key and returns a single `Resolved` record: the value in
force, its Effective Source, and the Shadowed Values it hides. Nothing else in the code base decides which source
wins; display (/config, panel, startup notice) and `Config` construction both read these records.
This module is pure: no file, environment or JSON access.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

SOURCES: tuple[str, ...] = ("default", "packaged_env", "user_env", "user", "project", "project_env", "local", "env", "flag")
RANK: dict[str, int] = {name: i for i, name in enumerate(SOURCES)}
JSON_SOURCES: tuple[str, ...] = ("user", "project", "local")
DOTENV_SOURCES: tuple[str, ...] = ("packaged_env", "user_env", "project_env")
ENV_SOURCES: tuple[str, ...] = (*DOTENV_SOURCES, "env")        # 用環境變數名稱表達值的來源：三個 .env 與真實環境
SHORT_LABELS: dict[str, str] = {"default": "—", "packaged_env": "pkg.env", "user_env": "user.env", "user": "user",
                                "project": "project", "project_env": "proj.env", "local": "local", "env": "env",
                                "flag": "flag"}


@dataclass(frozen=True)
class Candidate:
    """One value a source supplies for a key. `name` is the variable or flag it came from; `origin` the file path."""

    source: str
    value: Any
    name: str = ""
    origin: str = ""
    generated: bool = False     # User Scope 檔裡的自動產生預設值（Generated Default），不是使用者自己選的


@dataclass(frozen=True)
class Resolved:
    """The record kept per setting: value in force, Effective Source, and the lower values it hides."""

    key: str
    value: Any
    source: str
    name: str = ""
    origin: str = ""
    shadowed: tuple[Candidate, ...] = ()        # 被蓋過的較低來源（不含內建預設值），由高到低
    rejected: tuple[tuple[Candidate, str], ...] = ()    # 不採用的值與原因（型別不合格、或雲端 provider 不用 OPENAI_*）
    default: Any = None                         # 內建預設值
    generated: bool = False                     # 生效的值是 Generated Default：照樣佔 user 的順位，但不算使用者的選擇

    @property
    def effective(self) -> Candidate:
        return Candidate(self.source, self.value, self.name, self.origin, self.generated)

    @property
    def chosen(self) -> bool:
        """The value in force was written by someone (a file, an environment variable, a flag), not by Penna itself."""
        return self.source != "default" and not self.generated


def _rank(c: Candidate) -> float:
    """A Generated Default sits in User Scope's file but ranks just below ~/.penna/.env (ADR 0001, amendment 2026-12-09):
    the user's own .env edit beats a value Penna wrote; an Explicit Value keeps User's rank."""
    return RANK["user_env"] - 0.5 if c.generated else RANK[c.source]


def effective_rank(resolved: "Resolved") -> float:
    """The rank of the value in force, on the same scale as `RANK` (a Generated Default sits just below ~/.penna/.env)."""
    return _rank(resolved.effective)


def resolve(key: str, candidates: Iterable[Candidate],
            rejected: Iterable[tuple[Candidate, str]] = ()) -> Resolved:
    """Highest-ranked candidate wins; the other written values become its Shadowed Values (the built-in default is
    kept apart: it is not a written value). A "default" candidate is required."""
    ordered = sorted(candidates, key=_rank)
    if not ordered or ordered[0].source != "default":
        raise ValueError(f"{key} 缺少內建預設值")
    top = ordered[-1]
    return Resolved(key, top.value, top.source, top.name, top.origin, tuple(reversed(ordered[1:-1])), tuple(rejected),
                    ordered[0].value, top.generated)


class DotenvFile(NamedTuple):
    """One .env file as a Setting Source: which of the three it is, where it is, and the names it sets."""

    source: str                 # packaged_env、user_env 或 project_env
    path: str
    values: dict[str, str]


@dataclass(frozen=True)
class SettingDef:
    """How one setting key is carried by an environment variable and how that text is read."""

    key: str
    env: str
    parse: Callable[[str], Any]             # 環境變數文字 → 值；ValueError ＝ 這個值不合格，略過它
    default: Callable[[], Any]
    field: str = ""                         # Config 的欄位名稱；空字串＝同 key
    empty_ok: bool = False                  # 空字串也算有設（AGENT_LANGUAGE= 是關掉語言指示）
    local_only: bool = False                # 環境變數只給本機／OpenAI 相容端點用（OPENAI_*）；雲端 provider 絕不採用

    @property
    def config_field(self) -> str:
        return self.field or self.key


@dataclass(frozen=True)
class SourceInputs:
    """Everything outside the JSON layers that supplies setting values: .env files, real environment, flags.
    A snapshot kept for the whole session, so it holds only the variables that carry a setting and never prints."""

    real_env: Mapping[str, str] = field(default_factory=dict, repr=False)
    dotenv: tuple[DotenvFile, ...] = field(default=(), repr=False)
    flags: Mapping[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def collect(cls, names: frozenset[str], dotenv: Iterable[DotenvFile], injected: Iterable[str],
                flags: Mapping[str, Any]) -> "SourceInputs":
        """Real environment = os.environ minus the names that were copied in from .env files (those are not real)."""
        skip = set(injected)
        return cls({k: v for k, v in os.environ.items() if k in names and k not in skip},
                   tuple(DotenvFile(f.source, f.path, {k: v for k, v in f.values.items() if k in names}) for f in dotenv),
                   dict(flags))


def _env_candidate(d: SettingDef, source: str, raw: str | None, origin: str,
                   rejected: list[tuple[Candidate, str]]) -> Candidate | None:
    if raw is None or not (raw.strip() or d.empty_ok):
        return None                         # 沒設、或只有空白：視為沒設
    try:
        return Candidate(source, d.parse(raw), d.env, origin)
    except ValueError as e:
        rejected.append((Candidate(source, raw.strip(), d.env, origin), str(e)))
        return None


def resolve_settings(defs: Mapping[str, SettingDef], keys: Iterable[str], inputs: SourceInputs,
                     layers: Mapping[str, Mapping[str, Any]] | None = None, flag_names: Mapping[str, str] | None = None,
                     is_cloud: Callable[[Resolved], bool] = lambda _r: False, first: str = "provider",
                     generated: Collection[str] = ()) -> dict[str, Resolved]:
    """One `Resolved` record per key. `layers` is `Settings.layers` (JSON values per scope). Keys flagged
    `local_only` ignore their environment variables once the `first` key's record says `is_cloud`.
    `generated` names the User Scope keys whose file value is a Generated Default: they keep User's rank but are
    read as the built-in default of this moment, and `Resolved.chosen` is False for them (ADR 0002)."""
    layers = layers or {}
    flag_names = flag_names or {}
    out: dict[str, Resolved] = {}
    cloud = False
    all_keys = list(dict.fromkeys(keys))
    for key in sorted(all_keys, key=lambda k: k != first):           # `first` 先解析，其他鍵才知道要不要略過 OPENAI_*
        d = defs.get(key)
        candidates = [Candidate("default", d.default() if d else None)]
        rejected: list[tuple[Candidate, str]] = []
        if d is not None:
            env_candidates: list[Candidate] = []
            for f in inputs.dotenv:
                if c := _env_candidate(d, f.source, f.values.get(d.env), f.path, rejected):
                    env_candidates.append(c)
            if c := _env_candidate(d, "env", inputs.real_env.get(d.env), "", rejected):
                env_candidates.append(c)
            if d.local_only and cloud:
                rejected.extend((c, f"{d.env} 只給本機／OpenAI 相容端點用，雲端 provider 不採用") for c in env_candidates)
            else:
                candidates.extend(env_candidates)
        for scope in JSON_SOURCES:
            if key in layers.get(scope, {}):
                made = scope == "user" and key in generated
                candidates.append(Candidate(scope, d.default() if made and d is not None else layers[scope][key], key,
                                            generated=made))
        if key in inputs.flags:
            candidates.append(Candidate("flag", inputs.flags[key], flag_names.get(key, key)))
        out[key] = resolve(key, candidates, rejected)
        if key == first:
            cloud = is_cloud(out[key])
    return {k: out[k] for k in all_keys}


def source_label(source: str, name: str = "") -> str:
    """The Effective Source in words: 「local 範圍的設定」「環境變數 AGENT_MODEL」「命令列旗標 --model」."""
    if source in JSON_SOURCES:
        return f"{source} 範圍的設定"
    suffix = f" {name}" if name else ""
    return {"default": "內建預設值", "packaged_env": f"內建 .env 的{suffix}", "user_env": f"使用者 .env 的{suffix}",
            "project_env": f"專案 .env 的{suffix}", "env": f"環境變數{suffix}", "flag": f"命令列旗標{suffix}"}[source]


def describe(item: Resolved | Candidate) -> str:
    return source_label(item.source, item.name)


def short_label(resolved: Resolved) -> str:
    if resolved.generated:
        return "user（自動產生）"
    return SHORT_LABELS[resolved.source]


def visible_shadowed(resolved: Resolved) -> tuple[Candidate, ...]:
    """The hidden values worth a mark or a line: not a Generated Default, and, when the value in force is itself a
    Generated Default, not a value that says the same thing (a .env line that repeats the built-in default)."""
    return tuple(c for c in resolved.shadowed
                 if not c.generated and not (resolved.generated and c.value == resolved.value))


def shadow_summary(resolved: Resolved, fmt: Callable[[Any], str] = str, with_generated: bool = True) -> str:
    """「user 範圍的設定 = x；使用者 .env 的 AGENT_MODEL = y」: the values `resolved` hides, highest first. Empty when none.
    With `with_generated` False only the `visible_shadowed` ones are listed."""
    shown = resolved.shadowed if with_generated else visible_shadowed(resolved)
    return "；".join(f"{describe(c)} = {fmt(c.value)}" + ("（自動產生的預設值）" if c.generated else "") for c in shown)


def hidden_by_environment(resolved: Resolved) -> list[Candidate]:
    """Different JSON-file values hidden by a project .env or the real environment (what changed with ADR 0001;
    a flag above JSON was always so and needs no notice)."""
    if resolved.source not in ("project_env", "env"):
        return []
    return [c for c in resolved.shadowed if c.source in JSON_SOURCES and not c.generated and c.value != resolved.value]


def written_value_notice(resolved: Resolved, written: str, fmt: Callable[[Any], str] = str) -> str:
    """After a write to scope `written`: empty when nothing above that scope supplies the key (the write is in force,
    or it cleared the key to a lower source), else why it is not.
    「但 local 範圍的設定優先，目前值維持 0.9」「但 環境變數 AGENT_MODEL 優先，目前值維持 qwen」."""
    if RANK[resolved.source] <= RANK[written]:
        return ""
    who = describe(resolved)
    return f"但 {who}優先，目前值維持 {fmt(resolved.value)}" if resolved.source in JSON_SOURCES         else f"但 {who} 優先，目前值維持 {fmt(resolved.value)}"


def scoped_value_notice(key: str, by_scope: Mapping[str, Any], written: str, fmt: Callable[[Any], str] = str) -> str:
    """`written_value_notice` for a value only the three JSON layers can carry (a model node, a role's route): `by_scope`
    is what each layer holds for `key` right now, the just-written one included. Same resolver, same sentence."""
    candidates = [Candidate("default", None)] + [Candidate(s, v) for s, v in by_scope.items() if s in JSON_SOURCES]
    return written_value_notice(resolve(key, candidates), written, fmt)
