"""PDF / PPT 任务点：学习通把每页 ppt 渲成一张图，铺成一条超长页面。

完成条件不是「点开」，而是**翻到最后一页**（实测：滚到底后 `.ans-attach-ct`
立刻挂上 `ans-job-finished`）。多个附件只在各自的壳内定位阅读器。

耗时实测：12 页 ppt（高 14439px、视口 546）→ 30 步 × 0.45s ≈ 14s；
一节课有 4 个这样的任务点时约 1 分钟，比视频便宜得多。
"""
from __future__ import annotations

import asyncio
from typing import Any

from playwright.async_api import Frame, Page

SCREEN_HINT = "screen/file"

# 阅读器重定向后 URL 会变化；按实际可滚动区域定位，兼容 PDF.js 内层容器。
SCROLLER = """() => {
  const root = document.scrollingElement || document.documentElement;
  let best = root, range = root.scrollHeight - root.clientHeight;
  for (const el of document.querySelectorAll('#viewerContainer,main,section,div')) {
    if (el.clientHeight < 100 || el.clientWidth < 150 || el.scrollHeight - el.clientHeight <= range) continue;
    if (!/auto|scroll/.test(getComputedStyle(el).overflowY)) continue;
    best = el; range = el.scrollHeight - el.clientHeight;
  }
  return best;
}"""
INFO_JS = """() => {
  const el = (""" + SCROLLER + """)();
  return {h: el.scrollHeight, ch: el.clientHeight, top: Math.round(el.scrollTop),
    inner: el !== document.scrollingElement, ready: document.readyState !== 'loading' &&
    !!document.body && (el.scrollHeight > el.clientHeight ||
    !!document.querySelector('img,canvas,.page,embed,object,svg') || !!document.body.innerText.trim())};
}"""
SCROLL_JS = "(dy) => (" + SCROLLER + ")().scrollBy(0,dy)"


async def _reader(shell: Frame) -> Frame | None:
    await (await shell.frame_element()).scroll_into_view_if_needed(timeout=4000)
    for tick in range(24):
        frames = [shell]
        best, rank = None, (-1, -1)
        for frame in frames:
            if frame.is_detached():
                continue
            frames.extend(frame.child_frames)
            try:
                info = await asyncio.wait_for(frame.evaluate(INFO_JS), 2)
            except Exception:
                continue
            if not info['ready'] or info['ch'] < 100:
                continue
            span = info['h'] - info['ch']
            score = (int(span > 2) + int(frame != shell), span)
            if score > rank:
                best, rank = frame, score
        if best is not None and (rank[0] == 2 or tick >= 10):
            return best
        await asyncio.sleep(0.25)
    return None


async def read_all(page: Page, shell: Frame,
                   step_wait: float = 0.45, max_steps: int = 400) -> dict[str, Any]:
    """逐屏读取，持续测量懒加载后的高度；到底不等于平台已确认。"""
    steps = 0
    try:
        target = await asyncio.wait_for(_reader(shell), 12)
        if target is None:
            return {"ok": False, "err": "文档阅读器未加载"}
        await target.wait_for_load_state('domcontentloaded', timeout=6000)
        # 让滚轮事件落在实际阅读区，而不是滚动外面的章节页。
        viewer = await target.frame_element()
        await viewer.hover(timeout=4000)
        await target.evaluate("() => (" + SCROLLER + ")().scrollTo(0,0)")
        stable = 0
        last = None
        for _ in range(max_steps + 1):
            info = await asyncio.wait_for(target.evaluate(INFO_JS), 5)
            h, vh, top = info['h'], info['ch'], info['top']
            if vh > 0 and h > 0 and top + vh + 2 >= h and info['ready']:
                stable = stable + 1 if last == (h, top) else 0
                if stable >= 4:
                    return {"ok": True, "steps": steps, "height": h, "endTop": top,
                            "reach_end": True, "single_screen": h <= vh + 2,
                            "inner": info["inner"], "shell": target == shell}
            else:
                stable = 0
            if vh > 0 and top + vh + 2 < h:
                dy = min(h - vh - top, max(1, vh - min(80, vh // 4)))
                if info["inner"] or last == (h, top):
                    await asyncio.wait_for(target.evaluate(SCROLL_JS, dy), 5)
                else:
                    await page.mouse.wheel(0, dy)
                steps += 1
            last = (h, top)
            await asyncio.sleep(step_wait)
        reason = "文档未稳定到达末页"
    except Exception as exc:
        reason = "文档页面已失效" if shell.is_detached() else type(exc).__name__
    return {"ok": False, "steps": steps, "reach_end": False, "err": reason}