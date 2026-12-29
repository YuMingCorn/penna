"""Slash command handlers for model selection, reasoning effort, and reply language."""

from __future__ import annotations

from rich.text import Text

from penna.cli.commands.model_ops import (
    CLASSIFIER_FAIL_CLOSED_REMINDER,
    MODEL_ADD_USAGE,
    guided_model_add,
    model_setting_value,
    panel_model_add,
    parse_model_add,
    print_model_table,
    probe_nodes,
    register_node,
    remove_node,
    reprobe_node,
    route_shadow,
    sync_agent_models,
)
from penna.cli.commands.registry import (
    MODEL_SCOPE_DEFAULT,
    App,
    Result,
    active_screen,
    ask,
    can_prompt,
    command,
    record_setting,
    scope_path,
)
from penna.cli.commands.settings_cmd import apply_and_record, open_settings, parse_scope
from penna.cli.panels.widgets import SliderPromptPanel
from penna.cli.slider import preset_slider, slider_index
from penna.cli.tui_state import Choice
from penna.cli.views import model_effort_levels
from penna.config.primitives import LOCAL_PROVIDER, mask_url_password
from penna.context.settings import save_local_routing
from penna.model.pool import (
    VALID_ROLES,
    ModelNodeConfig,
    NoModelConfiguredError,
)
from penna.model.tiers import parse_tier_hint


async def _cmd_model_add(app: App, scope: str, args_parts: list[str]) -> Result:
    c = app.console
    if not args_parts:
        if can_prompt(app):
            if not await panel_model_add(app, scope):
                await guided_model_add(app, scope)
        else:
            c.print(Text(MODEL_ADD_USAGE, style="yellow"))
        return Result()
    positional, opts, bad = parse_model_add(args_parts)
    if bad:
        c.print(Text(bad, style="yellow"))
        return Result()
    if len(positional) < 2 or len(positional) > 4:
        c.print(Text(MODEL_ADD_USAGE, style="yellow"))
        return Result()
    nname, nurl = positional[0], positional[1]
    if nurl == "-":
        if opts.get("provider", LOCAL_PROVIDER) == LOCAL_PROVIDER:
            c.print(Text("位址寫 - 只適用雲端 provider（--provider anthropic、gemini 或 codex）。", style="yellow"))
            return Result()
        nurl = ""
    nmodel = positional[2] if len(positional) >= 3 else ""
    if len(positional) >= 4:
        parsed_tier = parse_tier_hint(positional[3])
        if parsed_tier is None:
            c.print(Text(f"未知層級 {positional[3]!r}；可用 tier1、tier2（相容 primary、fast、low）", style="yellow"))
            return Result()
        ntier = parsed_tier
    else:
        ntier = "tier1"
    await register_node(app, scope, ModelNodeConfig(name=nname, base_url=nurl, model=nmodel, tier=ntier, **opts))
    return Result()


async def _cmd_model_route(app: App, scope: str, args_parts: list[str]) -> Result:
    pool = app.agent.services.model_pool
    c = app.console
    if len(args_parts) != 2 or args_parts[0] not in VALID_ROLES:
        c.print(Text(f"用法：/model route <{'|'.join(VALID_ROLES)}> <節點名稱>", style="yellow"))
        return Result()
    if not pool.models:
        c.print(Text("尚未設定任何模型節點；先用 /model 或 /model add 新增", style="red"))
        return Result(error=True)
    role, target = args_parts[0], args_parts[1]
    if target not in pool.models:
        c.print(Text(f"找不到節點 {target!r}；先用 /model add 新增", style="red"))
        return Result()
    path = scope_path(app, scope)
    if shadow := route_shadow(app, role, scope, target):
        saved = save_local_routing(path, role, target)
        head = f"已寫入 {scope}：{path}" if saved else f"寫不進 {path}（設定檔格式異常）"
        c.print(Text(f"{head}；{shadow}。這次對話的分流沒有改，新設定下次啟動才換。", style="yellow"), soft_wrap=True)
        return Result()
    old_target = pool.lead_node_name() if role == "lead" else (pool.routing.get(role) or "")
    old_value = model_setting_value(old_target, pool.models.get(old_target) if old_target else None)
    node_name, new_model = pool.switch_role(role, target)
    if role in ("lead", "compact"):   # 背景摘要用的是這兩個角色的模型
        app.agent.discard_sidecar(f"/model route {role}")
    sync_agent_models(app, f"/model route {role}")
    saved = save_local_routing(path, role, node_name)
    setting_key = "model" if role == "lead" else f"model.{role}"
    record_setting(
        app,
        scope if saved else "session",
        setting_key,
        old_value,
        model_setting_value(node_name, new_model),
        "/model route",
    )
    note = f"（已寫入 {scope}：{path}）" if saved else "（僅本次對話有效）"
    c.print(Text(f"已將角色 {role} 分流至節點 {node_name}（{new_model.name or mask_url_password(str(getattr(new_model, 'base_url', '')))}）{note}",
                 style="green"))
    if role == "classifier" and not bool(getattr(app.cfg, "llm_judges_enabled", False)):
        c.print(Text(CLASSIFIER_FAIL_CLOSED_REMINDER, style="yellow"), soft_wrap=True)
    await reprobe_node(app, new_model)
    return Result()


async def _cmd_model_switch(app: App, raw: str) -> Result:
    pool = app.agent.services.model_pool
    c = app.console
    if not pool.is_configured:
        c.print(Text("尚未設定任何模型節點；請先輸入 /model 新增節點。", style="yellow"))
        return Result(error=True)

    if raw not in pool.models:
        prefix, sep, rest = raw.partition(":")
        target_node = prefix if sep and prefix in pool.models and rest.strip() else pool.role_node_name("lead")
        wanted = rest.strip() if target_node == prefix and sep else raw
        target = pool.models.get(target_node)
        if hasattr(target, "check_model"):           # 雲端：和 Claude Code 一樣先認別名、先確認模型存在再換
            wanted = target.full_name(wanted)
            refused = await target.check_model(wanted)
            if refused:
                cur_name = getattr(app.agent.scope.model, "name", "") or "(未設定)"
                c.print(Text(f"沒有切換：找不到模型 {wanted}（{refused}）；仍使用 {cur_name}",
                             style="red"), soft_wrap=True)
                return Result(error=True)
            raw = f"{target_node}:{wanted}" if target_node == prefix and sep else wanted
    known = set(pool.configs)
    old_node = pool.role_node_name("lead")
    old_value = model_setting_value(old_node, app.agent.scope.model)
    try:
        node_name, new_model = pool.switch_role("lead", raw)
    except NoModelConfiguredError as e:
        c.print(Text(str(e), style="yellow"))
        return Result(error=True)
    app.agent.discard_sidecar("/model")   # 換了模型：背景摘要的快取前綴與模型都不同了
    app.agent.scope.model = new_model
    classifier = getattr(app.agent.services.permissions, "classifier", None)
    if classifier is not None and getattr(app.cfg, "classifier_model", "") == "" and not pool.routing.classifier:
        classifier.model = pool.for_role("classifier")
    record_setting(app, "session", "model", old_value, model_setting_value(node_name, new_model), "/model")
    # 狀態全部改完才等網路：Esc 落在這裡時，lead 與分類器已經一致，只少了確認訊息
    resolve = getattr(new_model, "resolve_name", None)
    name = await resolve() if resolve else new_model.name
    c.print(f"已切換模型：{name}（節點 {node_name}）")
    if node_name not in known:
        c.print(Text(f"其他角色仍使用原節點的模型，沒有被改到（lead 改用複製出來的節點 {node_name}）。", style="dim"))
    await reprobe_node(app, new_model)
    return Result()


@command("/model", "", "顯示或切換模型", "config")
async def cmd_model(app: App, args: str) -> Result | None:
    raw = args.strip()
    c = app.console
    parts = raw.split()
    sub = parts[0].lower() if parts else ""
    scope = MODEL_SCOPE_DEFAULT
    if sub in ("add", "remove", "route"):           # Q7：寫檔的子指令可選範圍；use 只換這次對話，什麼都不寫
        try:
            words, scope = parse_scope(" ".join(parts[1:]), MODEL_SCOPE_DEFAULT)
        except ValueError as e:
            c.print(Text(str(e), style="red"))
            return Result(error=True)
        parts = [parts[0], *words]

    if sub == "" and can_prompt(app) and await open_settings(app, "Models"):
        return Result()
    if sub in ("", "list"):
        print_model_table(app)
        return Result()
    if sub in ("probe", "test"):
        return await probe_nodes(app, parts[1:])
    if sub == "add":
        return await _cmd_model_add(app, scope, parts[1:])
    if sub == "remove":
        return remove_node(app, scope, parts[1:])
    if sub == "route":
        return await _cmd_model_route(app, scope, parts[1:])
    if sub == "use":
        if len(parts) < 2:
            c.print(Text("用法：/model use <節點或模型>（例如 /model use ollama；/model list 看有哪些節點）", style="yellow"))
            return Result()
        raw = raw.split(None, 1)[1].strip()
    return await _cmd_model_switch(app, raw)

@command("/effort", "", "檢視或切換模型推論程度（若目前 provider 支援）", "config")
async def cmd_effort(app: App, args: str) -> Result | None:
    c = app.console
    model = app.agent.scope.model
    levels = model_effort_levels(model)
    if not levels:
        name = getattr(model, "name", "") or "目前模型"
        c.print(Text(f"目前的 provider／模型（{name}）不支援調整推論程度。", style="yellow"))
        return Result()
    current = getattr(app.cfg, "effort", None)
    want = args.strip().lower()
    if not want:
        opener = getattr(app.input_layer, "open_panel", None) or getattr(active_screen(app), "open_panel", None)
        if opener is not None and (can_prompt(app) or getattr(app, "screen", None) is not None):
            spec = preset_slider((("default", "default"), *((lv, lv) for lv in levels)), show_bar=True)
            start_val = current if current in levels else "default"
            panel = SliderPromptPanel(
                title="模型推論程度 (/effort)",
                spec=spec,
                index=slider_index(spec, start_val),
                subtitle=f"模型：{getattr(model, 'name', '') or '目前模型'} · 僅本次對話生效（不寫入設定檔）",
            )
            if await opener(panel):
                if not panel.confirmed:
                    return Result()
                want = str(panel.selected_value).lower()
        if not want:
            if can_prompt(app):
                choices = [Choice("default", "default", "回復 provider 預設", value="default")]
                choices.extend(Choice(lv, lv, value=lv) for lv in levels)
                default_choice = current if current in levels else "default"
                want = (await ask(app.input_layer.ask_choice, "選擇模型推論程度：", choices,
                                   default=default_choice)).lower()
                if not want:
                    return Result()
            else:
                shown = current or "預設"
                c.print(f"目前推論程度：{shown}")
                c.print(Text(f"支援的程度：{', '.join(levels)}（或 default 回復預設）", style="dim"))
                return Result()
    if want in ("default", "auto", "reset"):
        apply_and_record(app, "effort", None, "local", "/effort")
        c.print(Text("推論程度已回復為預設（由模型／provider 自行決定）。", style="green"))
        return Result()
    if want in levels:
        apply_and_record(app, "effort", want, "local", "/effort")
        c.print(Text(f"推論程度已切換為 {want}", style="green"))
        return Result()
    c.print(Text(f"不支援的推論程度 {want!r}；目前模型支援：{', '.join(levels)}（或 default 回復預設）", style="red"))
    return Result(error=True)

@command("/language", "", "顯示或切換回覆語言", "config")
async def cmd_language(app: App, args: str) -> Result | None:
    raw = args.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        # /language '' 或 /language "" 是關閉；引號包住的值去掉引號
        app.agent.reconfigure(language=raw[1:-1].strip())
        app.console.print(f"回覆語言：{app.agent.config.language or '（未設定，用模型預設）'}（下一輪起生效）")
        return Result()
    if not raw:
        if can_prompt(app):
            choices = [
                Choice("1", "繁體中文", value="繁體中文"),
                Choice("2", "English", value="English"),
                Choice("3", "日本語", value="日本語"),
                Choice("4", "關閉（用模型預設）", value=""),
                Choice("5", "自訂", "自行輸入語言", value="__custom__"),
            ]
            try:
                picked = (await app.input_layer.ask_choice("選擇回覆語言：", choices,
                                                           allow_free_text=True)).strip()
            except EOFError:
                return Result()
            if picked == "__custom__":
                try:
                    picked = (await app.input_layer.ask_text("輸入語言（留空＝關閉）：",
                                                             default=app.agent.config.language)).strip()
                except EOFError:
                    return Result()
            app.agent.reconfigure(language=picked)
            app.console.print(
                f"回覆語言：{app.agent.config.language or '（未設定，用模型預設）'}（下一輪起生效）"
            )
            return Result()
        app.console.print(f"回覆語言：{app.agent.config.language or '（未設定，用模型預設）'}")
        return Result()
    app.agent.reconfigure(language=raw)
    app.console.print(f"回覆語言：{app.agent.config.language}（下一輪起生效）")
