# GIGA Harness

GIGA Harness（`giga`）是在本機給單一開發者使用的 coding agent，以 OpenAI 相容端點（例如自架的 Qwen）為主要模型來源。

## Language

### Agent 角色

**Lead**：
與使用者直接對話、統籌整個工作階段的主 agent。
_Avoid_: main agent, parent agent, orchestrator

**Subagent**：
由 Lead 為單一任務臨時建立的一次性 agent，擁有獨立上下文，結束時只回傳最終報告。
_Avoid_: child agent, worker, helper

**Teammate**：
在工作階段中持續存在的 agent 成員，透過信箱收發訊息，閒置時會自動認領任務。
_Avoid_: worker, peer agent, helper

### 專案上下文

**專案說明檔**：
放在專案中、在每次工作階段開始時交給 agent 的專案規範文件，標準檔名為 `AGENTS.md`。
_Avoid_: AGENT.md, CLAUDE.md, rules file, system prompt

**Skill**：
一個含有 `SKILL.md` 的資料夾，描述一項可按需載入的做法，可附帶腳本與參考檔；分為使用者層級與專案層級。
_Avoid_: plugin, prompt template, command
