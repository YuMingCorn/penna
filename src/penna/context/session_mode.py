"""Session WAL permission_mode replay and Workspace Trust downgrade analysis helpers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from penna.config.modes import UNPROMPTED_MODES, normalize_mode
from penna.utils.json_text import loads_untrusted

__all__ = [
    "TrustDowngradeInfo",
    "compute_trust_downgrade",
    "replayed_permission_mode",
    "resolve_replayed_permission_mode",
]

_SETTING_CHANGED_MARK = b'"setting_changed"'
_PERMISSION_MODE_MARK = b'"permission_mode"'
_ALLOW_PREFIX = "permissions.allow="
_DEFAULT_MODE_PREFIX = "permissions.defaultMode="
_CONFIG_MODE_PREFIX = "config.permission_mode="


class SkippedRiskProto(Protocol):
    """Minimal structural protocol matching context.settings.RiskItem."""

    @property
    def kind(self) -> str: ...

    @property
    def detail(self) -> str: ...


@dataclass(frozen=True, slots=True)
class TrustDowngradeInfo:
    """Describes project allow rules or unprompted modes stripped or clamped due to untrusted workspace."""

    restricted: bool
    stripped_project_rules: int = 0
    clamped_default_mode: str | None = None
    clamped_session_mode: str | None = None
    reason: str = ""

    @property
    def downgraded(self) -> bool:
        """Return True when untrusted restriction actually removed allow rules or clamped a mode."""
        return self.restricted and (
            self.stripped_project_rules > 0
            or self.clamped_default_mode is not None
            or self.clamped_session_mode is not None
        )

    def to_payload(self) -> dict[str, object]:
        """Serialize downgrade details for the Web REST and snapshot payloads."""
        return {
            "restricted": self.restricted,
            "downgraded": self.downgraded,
            "strippedProjectRules": self.stripped_project_rules,
            "clampedDefaultMode": self.clamped_default_mode,
            "clampedSessionMode": self.clamped_session_mode,
            "reason": self.reason,
        }

    def tui_notice(self) -> str:
        """Format a concise TUI notice explaining the downgrade and pointing to /trust."""
        if not self.downgraded:
            return ""
        return f"權限降級：{self.reason}。若信任此工作區，請輸入 /trust 管理。"


def _parse_session_mode_record(line: bytes) -> str | None:
    if _SETTING_CHANGED_MARK not in line or _PERMISSION_MODE_MARK not in line:
        return None
    try:
        rec = loads_untrusted(line.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if not isinstance(rec, dict) or rec.get("kind") != "event":
        return None
    ev_obj = rec.get("event")
    if not isinstance(ev_obj, dict):
        return None
    if ev_obj.get("type") != "setting_changed":
        return None
    if ev_obj.get("scope") != "session" or ev_obj.get("key") != "permission_mode":
        return None
    raw_new = ev_obj.get("new")
    if not isinstance(raw_new, str) or not raw_new.strip():
        return None
    try:
        return normalize_mode(raw_new.strip())
    except ValueError:
        return None


def replayed_permission_mode(wal_path: Path | None) -> str | None:
    """Return the latest valid SettingChanged(scope='session', key='permission_mode') from a WAL file."""
    if wal_path is None:
        return None
    try:
        if not wal_path.is_file():
            return None
        last_mode: str | None = None
        with wal_path.open("rb") as fh:
            for line in fh:
                parsed = _parse_session_mode_record(line)
                if parsed is not None:
                    last_mode = parsed
        return last_mode
    except OSError:
        return None


def resolve_replayed_permission_mode(
    configured_mode: str,
    *,
    replayed_mode: str | None,
    restricted: bool,
    explicit_override: bool = False,
) -> tuple[str, str | None]:
    """Resolve effective permission mode from config and WAL replay, clamping unprompted modes when untrusted.

    Returns (effective_mode, clamped_from_mode). An explicit CLI override always wins over WAL replay.
    """
    base_mode = normalize_mode(configured_mode)
    if explicit_override or replayed_mode is None:
        return base_mode, None
    try:
        norm_replayed = normalize_mode(replayed_mode)
    except ValueError:
        return base_mode, None
    if restricted:
        if norm_replayed == "plan":
            return "plan", None
        if norm_replayed in UNPROMPTED_MODES:
            return "default", norm_replayed
    return norm_replayed, None


def compute_trust_downgrade(
    skipped: Sequence[SkippedRiskProto],
    *,
    restricted: bool,
    clamped_session_mode: str | None = None,
) -> TrustDowngradeInfo:
    """Compute whether untrusted workspace restriction stripped project allow rules or clamped modes."""
    if not restricted:
        return TrustDowngradeInfo(restricted=False)

    stripped_rules = 0
    clamped_default: str | None = None
    for item in skipped:
        if item.kind != "permission":
            continue
        detail = item.detail
        if detail.startswith(_ALLOW_PREFIX):
            stripped_rules += 1
        elif detail.startswith(_DEFAULT_MODE_PREFIX) and clamped_default is None:
            raw_val = detail.removeprefix(_DEFAULT_MODE_PREFIX).strip()
            clamped_default = raw_val or None
        elif detail.startswith(_CONFIG_MODE_PREFIX) and clamped_default is None:
            raw_val = detail.removeprefix(_CONFIG_MODE_PREFIX).strip()
            clamped_default = raw_val or None

    parts: list[str] = []
    if stripped_rules > 0:
        parts.append(f"已忽略 {stripped_rules} 條專案 permissions.allow 規則")
    if clamped_default is not None:
        parts.append(f"已將專案預設模式 {clamped_default} 降級為 default")
    if clamped_session_mode is not None:
        parts.append(f"已將對話先前模式 {clamped_session_mode} 降級為 default")

    if not parts:
        return TrustDowngradeInfo(restricted=True)

    reason = f"{'；'.join(parts)}（工作區尚未受信任，因此需要手動核准）"
    return TrustDowngradeInfo(
        restricted=True,
        stripped_project_rules=stripped_rules,
        clamped_default_mode=clamped_default,
        clamped_session_mode=clamped_session_mode,
        reason=reason,
    )
