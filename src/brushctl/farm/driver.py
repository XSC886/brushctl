"""驱动扩展。

Why not chrome.runtime.sendMessage from the SW?
    Chrome 语义：sendMessage 不会派发给「发送者自己」。扩展的 onMessage 就在
    SW 里，所以从 SW evaluate 出去的消息收不到自己的监听。

所以走桥：补丁 #7 往扩展里加一个 brcBridge.js 内容脚本，把页面的
window.postMessage 转成 chrome.runtime.sendMessage，再把回调结果 postMessage 回页面。
我们从 page.evaluate 发起，天然在「另一个扩展上下文」里，监听器能收到。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Mapping

from playwright.async_api import Page
from typing import TYPE_CHECKING
if TYPE_CHECKING:  # playwright 版本间 ServiceWorker 的导出位置不稳定
    from playwright.async_api import ServiceWorker  # noqa: F401
else:
    ServiceWorker = object  # type: ignore[assignment,misc]

BRIDGE_CALL_JS = """
async ([msg, timeout]) => {
  const id = 'brc-' + Math.random().toString(36).slice(2);
  return await new Promise((resolve) => {
    const onMsg = (e) => {
      if (e.data?.__brc_res === id) {
        window.removeEventListener('message', onMsg);
        resolve({ok: !e.data.err, data: e.data.data, err: e.data.err || null});
      }
    };
    window.addEventListener('message', onMsg);
    window.postMessage({__brc: 1, id, msg}, '*');
    setTimeout(() => {
      window.removeEventListener('message', onMsg);
      resolve({ok: false, data: null, err: 'bridge_timeout'});
    }, timeout);
  });
}
"""


async def call_extension(page: Page, message: Mapping[str, Any],
                         timeout_ms: int = 30_000) -> dict[str, Any]:
    """在任意页面里向扩展后台发一条消息，等回调。

    message 形如 {"messageType": "getUserInfo", "data": {...}}
    """
    return await page.evaluate(BRIDGE_CALL_JS, [dict(message), timeout_ms])


async def sw_eval(sw: Any, expr: str) -> Any:
    """在扩展 SW 里求值。适合直接读 chrome.storage / 调内部 API。"""
    return await sw.evaluate(f"async () => {{ return ({expr}); }}")


async def sw_storage_get(sw: Any, key: str | None = None) -> Any:
    k = "null" if key is None else json.dumps(key)
    return await sw_eval(sw, f"await chrome.storage.local.get({k})")


async def sw_get_extension_id(sw: Any) -> str:
    return await sw_eval(sw, "chrome.runtime.id")


async def wait_extension_login(page: Page, timeout_ms: int = 30_000) -> bool:
    """用 onlyGetUserInfo 探测扩展是否已有登录态（DX 账号）。"""
    deadline = asyncio.get_event_loop().time() + timeout_ms / 1000
    while asyncio.get_event_loop().time() < deadline:
        r = await call_extension(page, {"messageType": "onlyGetUserInfo"}, 5_000)
        data = r.get("data")
        if isinstance(data, dict) and (data.get("uid") or data.get("data", {}).get("uid")):
            return True
        await asyncio.sleep(1.0)
    return False


async def keepalive(page: Page, interval: float = 20.0) -> asyncio.Task:
    """MV3 SW 空闲 30s 会被回收，定时戳一下保活。

    注意：页面导航（`goto`）会让 `page.evaluate` 抛 `Execution context was
    destroyed`，**不能把它当成「保活失败就永久退出」**。以前异常直接 `return`，
    于是一次跳转之后保活线程就静默死掉，插件的 service worker 30 秒后被回收，
    面板状态从此读不到（现象：「进度突然不动了，但任务还在跑」）。现在连续
    `max_fail` 次失败才退出，中间继续重试。
    """
    max_fail = 5

    async def _loop() -> None:
        fails = 0
        while True:
            await asyncio.sleep(interval)
            try:
                await call_extension(page, {"messageType": "getSenderTabId"}, 5_000)
                fails = 0
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                fails += 1
                if fails >= max_fail:
                    return

    return asyncio.create_task(_loop())


async def wait_any_selector(page: Page, selectors: list[str],
                           timeout_ms: int = 60_000) -> str | None:
    """等页面里出现任一选择器，返回命中的那个（给各平台 ready 判定用）。"""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_ms / 1000
    while loop.time() < deadline:
        for sel in selectors:
            try:
                if await page.locator(sel).first.is_visible(timeout=500):
                    return sel
            except Exception:
                continue
        await asyncio.sleep(1.0)
    return None