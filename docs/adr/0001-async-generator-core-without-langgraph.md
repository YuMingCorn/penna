# 核心迴圈改為手寫 async generator，不再以 LangGraph 圖為核心

既有 `agent_core` 以 LangGraph 圖實作迴圈，權限靠 `interrupt()`，恢復時整個節點重跑，且需要 checkpointer。新需求要求 async generator 事件流、同一事件迴圈中並行多個 agent（子 agent、團隊成員、背景任務），因此核心改寫成 `async def query(...) -> AsyncIterator[Event]`。模型層直接使用 openai SDK 串流（才拿得到 `reasoning_content`）；既有工具、權限規則、壓縮演算法以純函式形式重用。

## Considered Options

- 保留 LangGraph，外包一層 `astream()` 轉事件：保留既有程式，但 interrupt 重跑語意與多 agent 並行難以掌控。
- 兩套並存：維護成本加倍。

## Consequences

LangGraph 專屬的接點（`pre_model_hook`、`model_call_wrapper`、`interrupt` 恢復格式）不再是擴充介面，改由 hooks 機制取代；`agent_core` / `agent_ext` / `agent_addons` 進入重用或淘汰清單。
