"""The complete User file `~/.penna/settings.json` and its baseline `settings.baseline.json`.

The User file lists every personal setting, model field and Operational Constant with its built-in default, so one
file shows everything. A later release must still be able to change a default, so Penna records what it wrote:

* **Slot**: one generated leaf of the file, `model.base_url`, `config.temperature`, `constants.READ_MAX_OUTPUT`.
  The `model` block carries name, base_url, provider, context_tokens (never a key: secrets stay in .env files).
  The `config` block carries the other personal settings. The `constants` block carries every registered constant.
  Settings that stay project-level (permission mode, worktrees, trace_dir) and the model-profile switches (their
  default depends on the model, so there is no single default to write) have no slot.
* **Baseline**: `{"schema": 1, "generated": {slot: value Penna wrote}, "explicit": [slot, ...]}`. A slot is
  Explicit when the user chose it (`/config set`, the panel, a hand edit, a value migrated from ~/.penna/.env) and
  then Penna never changes it. It is Generated when its value is still the recorded one (or the current built-in
  default): on upgrade it moves to the new built-in default and one startup line says so.

`sync_user_file` brings the file and the baseline up to date. `merge` is the pure part of it: it takes the file as
read, the baseline and what ~/.penna/.env supplies, and returns the new file, the new baseline and a report. Running
it twice changes nothing the second time. The file is written before the baseline, so a crash in between heals:
the next run sees the file already at the built-in default and re-records it.
"""

from __future__ import annotations

import copy
import json
import os
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from penna.config.defaults import CONSTANTS, without_overrides
from penna.config.primitives import mask_url_password
from penna.config.sources import DotenvFile, SourceInputs
from penna.config.specs import CONFIG_SPECS
from penna.context.config import PROFILE_REGISTRY, SETTING_DEFS, resolve_config_settings
from penna.utils.file_lock import file_lock
from penna.utils.redact import redact
from penna.utils.temp_files import sibling_temp, write_atomic

USER_FILE_NAME = "settings.json"
BASELINE_NAME = "settings.baseline.json"
SCHEMA = 1
LOCK_SECONDS = 10

# setting key -> its name inside the `model` block
MODEL_BLOCK_NAMES: Mapping[str, str] = {"model": "name", "base_url": "base_url", "provider": "provider",
                                        "context_tokens": "context_tokens"}
# settings that never get a slot: the key (a secret) and what stays project-level (Q2)
_NO_SLOT = frozenset({"api_key", "permission_mode", "worktrees", "trace_dir"})
# other spellings of a model-block key that settings.py still reads at the top level of a file
_LEGACY_TOP_LEVEL: Mapping[str, tuple[str, ...]] = {
    "base_url": ("base_url", "baseUrl", "url", "ip", "host", "port"),
    "context_tokens": ("context_tokens", "contextTokens"),
}
# other spellings inside the `model` block itself: settings.py reads `base_url` before these, so a generated
# `base_url` beside one of them would win and the endpoint the user wrote would be lost
_IN_BLOCK_ALIASES: Mapping[str, tuple[str, ...]] = {
    "base_url": ("baseUrl", "url", "ip", "host", "port"),
    "context_tokens": ("contextTokens",),
}
_BLOCK_ORDER = ("model", "config", "constants", "models", "permissions", "hooks", "mcpServers", "postEditChecks",
                "skillPaths", "autoMemoryDirectory")
# placeholders for what stays project-level: written empty, never tracked
_PLACEHOLDERS: Mapping[str, object] = {"hooks": {}, "mcpServers": {}, "postEditChecks": [], "skillPaths": [],
                                       "autoMemoryDirectory": ""}
_EMPTY_ROUTING: Mapping[str, str] = {"lead": "", "subagent": "", "compact": "", "memory": ""}
_MODELS_PARTS: Mapping[str, object] = {"nodes": {}, "routing": _EMPTY_ROUTING, "sampling": {}, "fallback_order": []}
_PERMISSION_PARTS = ("allow", "ask", "deny")


@dataclass(frozen=True)
class Slot:
    block: str          # "model", "config" or "constants"
    name: str           # key inside the block
    setting: str        # the /config key, or the constant's name

    @property
    def id(self) -> str:
        return f"{self.block}.{self.name}"


def _build_slots() -> tuple[Slot, ...]:
    slots = [Slot("model", name, key) for key, name in MODEL_BLOCK_NAMES.items()]
    slots += [Slot("config", key, key) for key in CONFIG_SPECS
              if key not in MODEL_BLOCK_NAMES and key not in _NO_SLOT and key not in PROFILE_REGISTRY]
    slots += [Slot("constants", name, name) for name in CONSTANTS]
    return tuple(slots)


SLOTS: tuple[Slot, ...] = _build_slots()
_BY_ID: dict[str, Slot] = {s.id: s for s in SLOTS}
_BY_SETTING: dict[str, Slot] = {s.setting: s for s in SLOTS if s.block != "constants"}
_BLOCK_SLOT_NAMES: dict[str, tuple[str, ...]] = {
    block: tuple(s.name for s in SLOTS if s.block == block)
    for block in ("model", "config", "constants")
}


def slot_for_setting(key: str) -> Slot | None:
    """The slot a /config key is generated into, or None for a key the User file does not list."""
    return _BY_SETTING.get(key)


def setting_keys(slot_ids: Iterable[str]) -> frozenset[str]:
    """/config keys behind `slot_ids` (constants are not settings and are left out)."""
    return frozenset(s.setting for i in slot_ids if (s := _BY_ID.get(i)) is not None and s.block != "constants")


def constant_names(slot_ids: Iterable[str]) -> frozenset[str]:
    return frozenset(s.setting for i in slot_ids if (s := _BY_ID.get(i)) is not None and s.block == "constants")


def builtin_defaults() -> dict[str, object]:
    """Slot id -> its built-in default now, with constant overrides switched off (a Generated Default never
    contains a value a settings file changed)."""
    with without_overrides():
        out: dict[str, object] = {}
        for slot in SLOTS:
            if slot.block == "constants":
                out[slot.id] = CONSTANTS[slot.setting].default
            else:
                d = SETTING_DEFS.get(slot.setting)
                out[slot.id] = d.default() if d is not None else None
        return out


def same(a: object, b: object) -> bool:
    """JSON-level equality: 1 equals 1.0, but True is not 1."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    return type(a) is type(b) and a == b


# ---- baseline ----------------------------------------------------------------------------------------------------

@dataclass
class Baseline:
    generated: dict[str, object] = field(default_factory=dict)     # slot id -> value Penna wrote
    explicit: set[str] = field(default_factory=set)                # slot ids the user chose
    present: bool = True            # False: there was no readable baseline file, so the User file predates it (or it was lost)

    def to_text(self) -> str:
        ordered = {i: self.generated[i] for i in _BY_ID if i in self.generated}
        ordered.update({i: v for i, v in self.generated.items() if i not in ordered})
        return json.dumps({"schema": SCHEMA, "generated": ordered, "explicit": sorted(self.explicit)},
                          ensure_ascii=False, indent=2) + "\n"

    def copy(self) -> Baseline:
        return Baseline(dict(self.generated), set(self.explicit), self.present)

    def __eq__(self, other: object) -> bool:
        return (isinstance(other, Baseline) and self.explicit == other.explicit
                and list(self.generated) == list(other.generated)
                and all(same(v, other.generated[i]) for i, v in self.generated.items()))


def read_json(path: Path) -> object:
    raw = path.read_bytes()
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
    return json.loads(text)


def read_baseline(folder: Path) -> Baseline:
    """The baseline next to the User file. Missing or unreadable gives an empty one with `present` False: a User file
    that exists without a baseline was written before it (or the baseline was lost), so every value in it counts as
    chosen and nothing the user pinned is ever replaced."""
    try:
        data = read_json(folder / BASELINE_NAME)
    except (OSError, ValueError, RecursionError):
        return Baseline(present=False)
    if not isinstance(data, dict):
        return Baseline(present=False)
    generated = data.get("generated")
    explicit = data.get("explicit")
    return Baseline({str(k): v for k, v in generated.items()} if isinstance(generated, dict) else {},
                    {str(i) for i in explicit} if isinstance(explicit, list) else set())


def update_baseline(folder: Path, mutate: Callable[[Baseline], None]) -> bool:
    """Read-modify-write the baseline; the caller holds the User file lock. Returns True when it was written."""
    old = read_baseline(folder)
    new = old.copy()
    new.present = True
    if not old.present:                 # the first baseline for a file that predates it: what is in it is the user's
        new.explicit |= _present_slots(folder / USER_FILE_NAME)
    mutate(new)
    if new == old and old.present:
        return False
    _write_text(folder / BASELINE_NAME, new.to_text())
    return True


def _present_slots(path: Path) -> set[str]:
    try:
        data = read_json(path)
    except (OSError, ValueError, RecursionError):
        return set()
    return {slot.id for slot in SLOTS if isinstance(data, dict) and slot_value(data, slot)[0]}


def record_explicit(folder: Path, slot_ids: Iterable[str]) -> None:
    def mutate(b: Baseline) -> None:
        for i in slot_ids:
            b.generated.pop(i, None)
            b.explicit.add(i)
    update_baseline(folder, mutate)


def record_generated(folder: Path, values: Mapping[str, object]) -> None:
    def mutate(b: Baseline) -> None:
        for i, v in values.items():
            b.explicit.discard(i)
            b.generated[i] = v
    update_baseline(folder, mutate)


# ---- reading a slot out of a file ----------------------------------------------------------------------------------

def _model_slot_hidden(data: Mapping[str, object], slot: Slot) -> bool:
    """settings.py reads other spellings of a model-block key too, and they win; a generated slot must not sit
    beside one (it would be read as a default and hide the value the user wrote there)."""
    if slot.block != "model":
        return False
    block = data.get("model")
    if not isinstance(block, dict):
        return bool(block) if "model" in data else False      # `"model": "name"` (legacy string)
    if any(block.get(alias) not in (None, "") for alias in _IN_BLOCK_ALIASES.get(slot.setting, ())):
        return True
    config = data.get("config")
    if isinstance(config, dict) and slot.setting in config:
        return True
    return any(data.get(alias) not in (None, "") for alias in _LEGACY_TOP_LEVEL.get(slot.setting, ()))


def slot_value(data: Mapping[str, object], slot: Slot) -> tuple[bool, object]:
    """(present, value) of one slot in a parsed User file. A slot hidden by another spelling counts as absent."""
    block = data.get(slot.block)
    if not isinstance(block, dict) or slot.name not in block or _model_slot_hidden(data, slot):
        return False, None
    return True, block[slot.name]


def classify(slot_id: str, value: object, baseline: Baseline, default: object) -> str:
    """'generated' when Penna wrote this value (the recorded one, or the built-in default now) and the user has not
    pinned it; otherwise 'explicit'. Without a baseline file everything in the User file is the user's."""
    if not baseline.present or slot_id in baseline.explicit:
        return "explicit"
    recorded = baseline.generated.get(slot_id, _MISSING)
    if recorded is not _MISSING and same(value, recorded):
        return "generated"
    return "generated" if same(value, default) else "explicit"


_MISSING = object()


def generated_slots(
    data: Mapping[str, object],
    baseline: Baseline,
    *,
    defaults: Mapping[str, object] | None = None,
) -> frozenset[str]:
    """Slot ids in a parsed User file whose value is a Generated Default."""
    eff_defaults = defaults if defaults is not None else builtin_defaults()
    found: set[str] = set()
    for slot in SLOTS:
        present, value = slot_value(data, slot)
        if present and classify(slot.id, value, baseline, eff_defaults[slot.id]) == "generated":
            found.add(slot.id)
    return frozenset(found)


# ---- the pure merge -------------------------------------------------------------------------------------------------

@dataclass
class SyncReport:
    path: str = ""
    created: bool = False
    added: list[str] = field(default_factory=list)                             # slot ids
    updated: list[tuple[str, object, object]] = field(default_factory=list)    # (slot id, old, new)
    retired: list[str] = field(default_factory=list)
    migrated: list[str] = field(default_factory=list)                       # slot ids copied from ~/.penna/.env
    errors: list[str] = field(default_factory=list)
    changed: bool = False

    def notices(self) -> list[str]:
        """The startup lines (繁體中文): what was created or moved, one line each."""
        lines: list[str] = []
        if self.created:
            lines.append(f"· 已建立使用者設定檔 {self.path}：每個設定與常數都寫出內建預設值；"
                         "之後預設值更新時，沒被你改過的值會自動跟著更新")
            if self.migrated:
                lines.append(f"· 已把 ~/.penna/.env 裡的 {'、'.join(_label(i) for i in self.migrated)} 複製進去；"
                             "金鑰仍留在 .env")
        elif self.added:
            lines.append(f"· 已在 {self.path} 補上 {len(self.added)} 個新設定：{_join_labels(self.added)}")
        if self.updated:
            shown = [f"{_label(i)}: {_show(old)} → {_show(new)}" for i, old, new in self.updated[:8]]
            more = f"，等共 {len(self.updated)} 項" if len(self.updated) > 8 else ""
            lines.append(f"· 內建預設值有更新，已同步到 {self.path}（你自己改過的值不動）：{'、'.join(shown)}{more}")
        if self.retired:
            lines.append(f"· 已從 {self.path} 移除不再使用的預設值：{_join_labels(self.retired)}")
        return lines


def _label(slot_id: str) -> str:
    slot = _BY_ID.get(slot_id)
    return slot.setting if slot is not None else slot_id


def _join_labels(ids: list[str], limit: int = 6) -> str:
    shown = "、".join(_label(i) for i in ids[:limit])
    return shown + (f"…共 {len(ids)} 項" if len(ids) > limit else "")


def _show(value: object) -> str:
    return json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value


def _ordered_block(block: Mapping[str, object], block_name: str) -> dict[str, object]:
    names = _BLOCK_SLOT_NAMES.get(block_name, ())
    out: dict[str, object] = {n: block[n] for n in names if n in block}
    out.update({k: v for k, v in block.items() if k not in out})
    return out


def merge(
    existing: Mapping[str, object] | None,
    baseline: Baseline,
    defaults: Mapping[str, object],
    carried: Mapping[str, object] | None = None,
    blocked: Collection[str] = (),
) -> tuple[dict[str, object], Baseline, SyncReport]:
    """Bring a User file up to date. `existing` is the parsed file (None = there is none yet), `defaults` the built-in
    default of every slot, `carried` the non-default values ~/.penna/.env supplies per slot (copied in as Explicit),
    `blocked` the slots whose .env value cannot be copied (a generated value would hide it, so none is written)."""
    carried = carried or {}
    report = SyncReport(created=existing is None)
    out: dict[str, object] = copy.deepcopy(dict(existing)) if existing is not None else {}
    new = baseline.copy()
    new.present = True
    blocks: dict[str, dict[str, object] | None] = {}
    for name in ("model", "config", "constants"):
        raw = out.get(name)
        if isinstance(raw, dict):
            blocks[name] = {str(k): v for k, v in raw.items()}
        elif raw is None or (name == "model" and raw == ""):
            blocks[name] = {}
        else:
            blocks[name] = None             # not an object: the loader reports it; this file is left as it is
    work: dict[str, object] = {**out, **{n: b for n, b in blocks.items() if b is not None}}
    for slot in SLOTS:
        block = blocks[slot.block]
        if block is None:
            continue
        default = defaults[slot.id]
        present, value = slot_value(work, slot)
        if present:
            if classify(slot.id, value, baseline, default) == "explicit":
                new.generated.pop(slot.id, None)
                new.explicit.add(slot.id)
            else:
                if not same(value, default):
                    report.updated.append((slot.id, value, default))
                    block[slot.name] = default
                new.explicit.discard(slot.id)
                new.generated[slot.id] = default
            continue
        if slot.name in block or _model_slot_hidden(work, slot) or slot.id in blocked:
            continue                        # hidden behind another spelling, or its .env value cannot be copied
        if slot.id in carried:
            block[slot.name] = carried[slot.id]
            new.generated.pop(slot.id, None)
            new.explicit.add(slot.id)
            report.migrated.append(slot.id)
        else:
            block[slot.name] = default
            new.explicit.discard(slot.id)
            new.generated[slot.id] = default
        report.added.append(slot.id)
    for slot_id in [i for i in new.generated if i not in _BY_ID]:      # a slot this release no longer has
        recorded = new.generated.pop(slot_id)
        block_name, _, name = slot_id.partition(".")
        block = blocks.get(block_name)
        if block is not None and name in block and same(block[name], recorded):
            del block[name]
            report.retired.append(slot_id)
    new.explicit = {i for i in new.explicit if i in _BY_ID}
    for name, block in blocks.items():
        if block is not None:
            out[name] = _ordered_block(block, name)
    _add_containers(out)
    ordered = {k: out[k] for k in _BLOCK_ORDER if k in out}
    ordered.update({k: v for k, v in out.items() if k not in ordered})
    report.changed = existing is None or ordered != dict(existing)
    return (ordered if report.changed else copy.deepcopy(dict(existing or {}))), new, report


def _add_containers(out: dict[str, object]) -> None:
    """The blocks that belong to the project stay empty placeholders; `models` and `permissions` get their parts."""
    models = out.get("models")
    if models is None:
        out["models"] = copy.deepcopy(dict(_MODELS_PARTS))
    elif isinstance(models, dict):
        for part, empty in _MODELS_PARTS.items():
            models.setdefault(part, copy.deepcopy(empty))
    perms = out.get("permissions")
    if perms is None:
        out["permissions"] = {part: [] for part in _PERMISSION_PARTS}
    elif isinstance(perms, dict):
        for part in _PERMISSION_PARTS:
            perms.setdefault(part, [])
    for name, empty in _PLACEHOLDERS.items():
        legacy = name == "mcpServers" and "mcp_servers" in out
        if name not in out and not legacy:
            out[name] = copy.deepcopy(empty)


# ---- what ~/.penna/.env supplies ----------------------------------------------------------------------------------

def _looks_secret(value: object) -> bool:
    """A value that holds a password or key (URL userinfo, a ?key= query, an sk- token, an api_key field): never copy it into JSON."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return mask_url_password(text) != text or redact(text) != text


def carried_from_env(
    user_env: DotenvFile | None,
    packaged_env: DotenvFile | None = None,
) -> tuple[dict[str, object], set[str]]:
    """(values, blocked): per slot id, what ~/.penna/.env sets that differs from the built-in default and can be copied
    into JSON; and the slots whose .env value cannot be copied (a URL with a password or key in it, a value the setting
    does not accept). Only non-secret settings have a slot, so a key is never copied."""
    if user_env is None:
        return {}, set()
    carried: dict[str, object] = {}
    blocked: set[str] = set()
    with without_overrides():
        resolved = resolve_config_settings(SourceInputs(dotenv=tuple(f for f in (packaged_env, user_env) if f is not None)))
        defaults = builtin_defaults()
    for slot in SLOTS:
        r = resolved.get(slot.setting) if slot.block != "constants" else None
        if r is None:
            continue
        if any(c.source == "user_env" for c, _why in r.rejected):
            blocked.add(slot.id)
            continue
        if r.source != "user_env" or same(r.value, defaults[slot.id]):
            continue
        value = r.value
        try:
            CONFIG_SPECS[slot.setting].coerce(value)
        except ValueError:
            blocked.add(slot.id)
            continue
        if _looks_secret(value):
            blocked.add(slot.id)
            continue
        carried[slot.id] = value
    return carried, blocked


# ---- the file on disk -------------------------------------------------------------------------------------------

def _write_text(path: Path, text: str) -> None:
    """Atomic: a temp file in the same folder, then replace. A crash leaves the old file or the new one."""
    data = text.encode("utf-8")
    if path.exists():
        write_atomic(path, data)
        return
    tmp = sibling_temp(path.parent)
    replaced = False
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
        replaced = True
    finally:
        if not replaced:
            tmp.unlink(missing_ok=True)


def _dump(data: Mapping[str, object]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def sync_user_file(folder: Path, user_env: DotenvFile | None = None, packaged_env: DotenvFile | None = None) -> SyncReport:
    """Create the User file in `folder` (~/.penna) or bring it up to date, and update the baseline. Never raises:
    a file Penna cannot parse is left alone, and a failure to write (read-only folder, lock timeout) is reported."""
    path = folder / USER_FILE_NAME
    report = SyncReport(path=str(path))
    wrote_file = False
    try:
        carried, blocked = carried_from_env(user_env, packaged_env)
        folder.mkdir(parents=True, exist_ok=True)
        with file_lock(folder / f"{USER_FILE_NAME}.lock", LOCK_SECONDS):
            existing: dict[str, object] | None = None
            if path.is_file():
                try:
                    parsed = read_json(path)
                except (OSError, ValueError, RecursionError) as e:
                    report.errors.append(f"{path}: 無法解析，沒有補上預設值（{e}）")
                    return report
                if not isinstance(parsed, dict):
                    report.errors.append(f"{path}: 設定檔必須是 JSON 物件，沒有補上預設值")
                    return report
                existing = parsed
            baseline = read_baseline(folder)
            data, new_baseline, report = merge(existing, baseline, builtin_defaults(), carried, blocked)
            report.path = str(path)
            if report.changed:
                _write_text(path, _dump(data))
                wrote_file = True
            if report.changed or new_baseline != baseline or not (folder / BASELINE_NAME).is_file():
                _write_text(folder / BASELINE_NAME, new_baseline.to_text())
    except (OSError, TimeoutError) as e:
        if not wrote_file:              # nothing was written: do not announce a file that is not there
            report.created = report.changed = False
            report.added, report.updated, report.retired, report.migrated = [], [], [], []
        report.errors.append(f"{path}: 無法更新預設值（{e}）")
    return report


__all__ = [
    "BASELINE_NAME",
    "SLOTS",
    "USER_FILE_NAME",
    "Baseline",
    "Slot",
    "SyncReport",
    "builtin_defaults",
    "classify",
    "constant_names",
    "generated_slots",
    "merge",
    "read_baseline",
    "record_explicit",
    "record_generated",
    "same",
    "setting_keys",
    "slot_for_setting",
    "slot_value",
    "sync_user_file",
    "update_baseline",
]
