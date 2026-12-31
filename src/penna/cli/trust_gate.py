"""Interactive and non-interactive workspace trust checks for local and SSH targets."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from penna.config.primitives import env_str
from penna.permission.trust import (
    Trust,
    TrustDecision,
    TrustStore,
    WorkspaceRiskSummary,
    scan_workspace_risks,
)
from penna.utils.gitroot import project_trust_root
from penna.utils.remote import canonicalize_remote_uri, is_remote_uri

if TYPE_CHECKING:
    from rich.text import Text

    from penna.cli.theme import Theme


class ConsoleLike(Protocol):
    @property
    def encoding(self) -> str: ...
    def print(self, *objects: object, end: str = "\n") -> None: ...


def _safe(console: ConsoleLike, text: str) -> str:
    from penna.cli.render import safe

    enc = getattr(console, "encoding", None)
    return safe(enc if isinstance(enc, str) else None, text)


def _theme() -> Theme:
    from penna.cli.theme import current_theme

    return current_theme()


def _risk_lines(console: ConsoleLike, risks: WorkspaceRiskSummary) -> Text:
    from rich.text import Text

    out = Text()
    for line in risks.bullets():
        out.append(f"  · {_safe(console, line)}\n")
    return out


def _restricted_notice(console: ConsoleLike, root: Path, risks: WorkspaceRiskSummary, how_to_trust: str) -> None:
    from rich.text import Text

    note = Text(f"受限模式：{_safe(console, str(root))}\n這個資料夾還沒有信任，已略過它會自動執行的內容與端點設定：\n",
                style="yellow")
    note.append_text(_risk_lines(console, risks))
    note.append(f"聊天、讀寫檔案與說明檔照常可用（專案 Skill 需信任後才載入）。{how_to_trust}")
    console.print(note)


def _ask_trust(
    console: ConsoleLike,
    root: Path,
    risks: WorkspaceRiskSummary,
    input_fn: Callable[[], str] | None,
) -> str:
    from rich.panel import Panel
    from rich.text import Text

    body = Text(f"你是否信任這個專案資料夾？\n\n  {_safe(console, str(root))}\n\n"
                "它帶有下列設定，信任後 penna 才會執行或採用：\n")
    body.append_text(_risk_lines(console, risks))
    body.append("\n  [1 / y] 信任並記住（寫入使用者層的 trust.json）\n"
                "  [2 / s] 僅本次對話信任\n"
                "  [3 / n] 不信任（預設）：以受限模式繼續，略過上面這些；聊天、讀寫檔案與說明檔照常")
    console.print(Panel(body, title="工作區信任確認 · penna", border_style=_theme().accent, expand=False,
                        padding=(1, 2)))
    try:
        console.print("請選擇 [1/y, 2/s, 3/n]（預設 3）：", end="")
        return ((input_fn or input)() or "").strip().lower()
    except EOFError:
        console.print()
        return ""
    except KeyboardInterrupt:
        console.print()
        raise


def _ask_remote_trust(console: ConsoleLike, canonical_uri: str, input_fn: Callable[[], str] | None) -> str:
    from rich.panel import Panel
    from rich.text import Text

    body = Text(
        f"你是否信任這個遠端 SSH 工作區？\n\n  {_safe(console, canonical_uri)}\n\n"
        "遠端專案的 .penna/ hook、MCP、.env 與 postEditChecks 在 v1 保持停用；\n"
        "此確認用於記錄對該遠端目標的連線信任：\n\n"
        "  [1 / y] 信任並記住（寫入使用者層的 trust.json）\n"
        "  [2 / s] 僅本次對話信任\n"
        "  [3 / n] 不信任（預設）：以受限模式繼續"
    )
    console.print(Panel(body, title="遠端工作區信任確認 · penna", border_style=_theme().accent, expand=False,
                        padding=(1, 2)))
    try:
        console.print("請選擇 [1/y, 2/s, 3/n]（預設 3）：", end="")
        return ((input_fn or input)() or "").strip().lower()
    except EOFError:
        console.print()
        return ""
    except KeyboardInterrupt:
        console.print()
        raise


def ensure_remote_workspace_trust(
    canonical_uri: str,
    console: ConsoleLike,
    *,
    store: TrustStore | None = None,
    explicit_trust: bool = False,
    interactive: bool | None = None,
    input_fn: Callable[[], str] | None = None,
) -> TrustDecision:
    """Confirm or check persisted trust for a canonical `ssh://` remote workspace URI."""
    canonical = canonicalize_remote_uri(canonical_uri)
    risks = WorkspaceRiskSummary(Path("."))
    env_trust = env_str("AGENT_TRUST").lower() in ("1", "true", "yes", "on")
    if explicit_trust or env_trust:
        return TrustDecision(Trust.SESSION, risks)
    active_store = store or TrustStore.load()
    if active_store.is_trusted(canonical):
        return TrustDecision(Trust.REMEMBERED, risks)
    if not (sys.stdin.isatty() if interactive is None else interactive):
        return TrustDecision(Trust.RESTRICTED, risks)

    from rich.text import Text

    answer = _ask_remote_trust(console, canonical, input_fn)
    if answer in ("1", "y", "yes"):
        if active_store.trust(canonical):
            console.print(Text(f"· 已信任並記錄至 {active_store.path}", style="green"))
            return TrustDecision(Trust.REMEMBERED, risks)
        console.print(Text(f"· 無法寫入 {active_store.path}，只有這次對話信任這個遠端工作區。", style="yellow"))
        return TrustDecision(Trust.SESSION, risks)
    if answer in ("2", "s", "session"):
        console.print(Text("· 僅本次對話信任此遠端工作區。", style="dim"))
        return TrustDecision(Trust.SESSION, risks)
    return TrustDecision(Trust.RESTRICTED, risks)


def ensure_workspace_trust(
    workdir: Path | str,
    console: ConsoleLike,
    *,
    store: TrustStore | None = None,
    explicit_trust: bool = False,
    interactive: bool | None = None,
    input_fn: Callable[[], str] | None = None,
    home: Path | None = None,
) -> TrustDecision:
    if isinstance(workdir, str) and is_remote_uri(workdir):
        return ensure_remote_workspace_trust(
            workdir,
            console,
            store=store,
            explicit_trust=explicit_trust,
            interactive=interactive,
            input_fn=input_fn,
        )
    root = Path(workdir).expanduser().resolve()
    trust_target = project_trust_root(root, home=home)
    env_trust = env_str("AGENT_TRUST").lower() in ("1", "true", "yes", "on")
    if explicit_trust or env_trust:
        return TrustDecision(Trust.SESSION, WorkspaceRiskSummary(root))
    store = store or TrustStore.load()
    if store.is_trusted(root, home=home):
        return TrustDecision(Trust.REMEMBERED, WorkspaceRiskSummary(root))

    risks = scan_workspace_risks(root, home=home, cwd=root)
    if not risks.has_risks:
        return TrustDecision(Trust.OPEN, risks)
    if not (sys.stdin.isatty() if interactive is None else interactive):
        _restricted_notice(console, trust_target, risks, "要載入這些設定，請加上 --trust 或設定 AGENT_TRUST=1。")
        return TrustDecision(Trust.RESTRICTED, risks)

    from rich.text import Text

    answer = _ask_trust(console, trust_target, risks, input_fn)
    if answer in ("1", "y", "yes"):
        if store.trust(trust_target):
            console.print(Text(f"· 已信任並記錄至 {store.path}", style="green"))
            return TrustDecision(Trust.REMEMBERED, risks)
        console.print(Text(f"· 無法寫入 {store.path}，只有這次對話信任這個資料夾。", style="yellow"))
        return TrustDecision(Trust.SESSION, risks)
    if answer in ("2", "s", "session"):
        console.print(Text("· 僅本次對話信任此資料夾。", style="dim"))
        return TrustDecision(Trust.SESSION, risks)
    _restricted_notice(console, trust_target, risks, "之後要信任這個資料夾，請輸入 /trust add 後重新啟動 penna。")
    return TrustDecision(Trust.RESTRICTED, risks)
