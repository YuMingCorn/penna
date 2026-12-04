"""用 30 行看懂 penna 的 async generator：yield 停住、await 讓出、取消落在哪一行。

結構照 penna 縮小：
  model_stream()  ≈ model/client.py OpenAIModel._read   （等網路，一段一段 yield）
  query()         ≈ runtime/loop.py query               （拉模型、跑工具、yield 事件）
  run_once()      ≈ cli/app.py run_once                 （async for 拉事件、交給畫面）
  background()    ≈ 背景子代理／團隊成員                （證明 await 時別人可以跑）

執行：python docs/penna-async-yield-demo.py
"""

import asyncio
import time

T0 = time.perf_counter()


def log(who: str, msg: str) -> None:
    print(f"{time.perf_counter() - T0:5.2f}s  {who:<10} {msg}", flush=True)


async def model_stream():
    for word in ["我", "來", "讀", "檔"]:
        await asyncio.sleep(0.3)                 # 等網路：在這裡讓出 event loop
        log("model", f"yield {word!r}")
        yield word                               # 交出一段字，停在這裡等下一次拉取


async def query():
    log("query", "開始執行（第一次被拉才會跑到這行）")
    try:
        async for w in model_stream():
            yield ("TextDelta", w)
        log("query", "模型講完，跑工具（2 秒）")
        await asyncio.sleep(2)                   # 像 Bash 工具
        yield ("ToolResult", "ok")
        yield ("Done", "")
    except asyncio.CancelledError:
        log("query", "在 await 點收到 CancelledError：寫回已完成的結果，再往外丟")
        raise


async def run_once():
    async for e in query():
        log("run_once", f"畫面顯示 {e}")


async def background():
    i = 0
    while True:
        await asyncio.sleep(0.5)
        i += 1
        log("background", f"背景工作還在跑 #{i}")


async def scenario_lazy():
    print("\n=== 情境 1：呼叫 query() 不會執行它，要拉才會跑 ===")
    gen = query()
    log("main", "已經呼叫 query()，拿到 generator，但還沒拉")
    await asyncio.sleep(0.5)
    log("main", "現在拉第一個事件")
    first = await gen.__anext__()
    log("main", f"拿到 {first}；query() 現在停在 yield")
    await gen.aclose()


async def scenario(cancel_after: float | None):
    title = "正常跑完" if cancel_after is None else f"{cancel_after} 秒時按 Ctrl-C"
    print(f"\n=== 情境：{title}（背景工作同時在跑）===")
    bg = asyncio.create_task(background())
    task = asyncio.create_task(run_once())      # 像 cli/app.py run_prompt
    if cancel_after is not None:
        await asyncio.sleep(cancel_after)
        log("main", "Ctrl-C → task.cancel()")   # 像 RequestInterrupter.interrupt
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        log("main", "請求已取消；CLI 繼續等下一個輸入")
    bg.cancel()


async def main():
    global T0
    await scenario_lazy()
    T0 = time.perf_counter()
    await scenario(None)
    T0 = time.perf_counter()
    await scenario(2.0)


asyncio.run(main())
