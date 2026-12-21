"""视频 CDN 修补：把 cldisk 的视频请求统一换到行为正常的边缘节点。

为什么需要
----------
2026-12-01 实测：学习通 2026 版的课程视频放在 `sN.cldisk.com`（`s2.aichaoxing.com`
是 `s2.cldisk.com` 的别名）。同一台机器、同一个 Cookie、同一个 iframe，
1.2/1.3 的章节能正常播完，1.1/1.5/2.1/2.2/2.3 却永远 `readyState=0`、
`duration=NaN`、`v.error.code=4`
（`PIPELINE_ERROR_READ: FFmpegDemuxer: data source error`）。

把请求原样拿下来对比，问题是 **s2 这个边缘节点的 Range 实现坏了**：

    同一对象 `…/61/e0/fa/…/sd.mp4`
      Range: bytes=0-262143      → 206  Content-Range: bytes 0-262143/**30205228**
      Range: bytes=0-524287      → 206  Content-Range: bytes 0-524287/**30205228**
      Range: bytes=0-786431      → 断流（收到 524288 字节就 close，声称该有 786432）
      Range: bytes=0-2097151     → 断流（同样只给 524288）
      Range: bytes=1048576-…     → 206  Content-Range: …/**23197964**   ← 总长自相矛盾

两点致命：① 总长报错（偏移 0 处 30.2 MB、偏移 1 MiB 处 23.2 MB），Chromium 会把
`Content-Length` 和 `Content-Range` 一对，立刻 `ERR_CONTENT_LENGTH_MISMATCH`；
② 从 0 起、跨度 > 512 KiB 的请求直接被掐断。

而**同一个对象在 `s1.cldisk.com` 上完全正常**：2 MiB 跨度、尾部区间都完整返回，
总长一致报 23197964。所以这里只做一件事 —— 把发往坏节点的请求改投好节点。

实测对照（本地页面，非学习通账号，不影响正在跑的任务）

    原样（s2）  dur=NaN      rs=0  paused=true   err=4  `ERR_CONTENT_LENGTH_MISMATCH`
    换成 s1     dur=710.805  rs=4  paused=false  t=7.96  正常播放

实现要点
--------
* 用 `route.continue_(url=…)` 而不是 `fetch()` + `fulfill()`：媒体请求是长连接、
  边下边播，`route.fetch()` 必须把整个响应体缓冲完才返回，Chromium 等不到数据就
  直接 abort（实测 `Route.fetch: aborted`）。改去向则由浏览器自己流式拉，进度回调、
  Range 续传、CORS 全都不变。
* **不按跨度挑**：两边报的总长不一样，混着用会重新引入 `CONTENT_LENGTH_MISMATCH`。
  统一走好节点，数据视图才一致。
* 换节点失败就回退原 URL —— 不比如今更坏。
* 两边的 `access-control-allow-origin` 都是 `*`，所以跨 host 不会撞 CORS。
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit, urlunsplit

from playwright.async_api import BrowserContext, Route

# 换到哪个节点。s1 实测正常；写成常量便于哪天它也不行了直接改。
GOOD_HOST = "s1.cldisk.com"

# 哪些 Host 需要换。`s2.aichaoxing.com` 是 `s2.cldisk.com` 的别名，行为一样。
BAD_HOSTS = {"s2.cldisk.com", "s2.aichaoxing.com", "s3.cldisk.com", "s4.cldisk.com"}

# 已经命中的次数，只用来看修补有没有生效（调试用，不参与逻辑）。
_hits = 0
_misses = 0


def needs_patch(url: str) -> bool:
    """这条请求要不要换节点：只看 Host。"""
    return (urlsplit(url).hostname or "").lower() in BAD_HOSTS


def _rewrite(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, GOOD_HOST, parts.path, parts.query, parts.fragment))


async def _handle(route: Route) -> None:
    global _hits, _misses
    url = route.request.url
    if not needs_patch(url):
        _misses += 1
        await route.continue_()
        return
    _hits += 1
    try:
        await route.continue_(url=_rewrite(url))
    except Exception:  # noqa: BLE001
        await route.continue_()


async def install(context: BrowserContext) -> None:
    """给这个 context 装上修补（context 级 route，对其下所有页面与 iframe 生效）。"""
    try:
        await context.route("**/*.mp4*", _handle)
    except Exception:  # noqa: BLE001
        pass


def stats() -> dict[str, Any]:
    """修补的当前配置与命中计数。"""
    return {"good_host": GOOD_HOST, "bad_hosts": sorted(BAD_HOSTS),
            "patched": _hits, "passed": _misses}
