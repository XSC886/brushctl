"""SideBar 驱动层：不碰搜题接口，直接操作插件自己的「视频助手 / 解题助手」。

思路（照搬插件的手动路径）：
  1. 把插件的刷课设置直接写进它自己的 `chrome.storage.local`（键前缀 college_ai_），
     等于在 UI 上把「自动答题=是 / 自动提交=是 / 完成后跳下一节 / 1.5 倍速」提前勾好；
  2. 打开平台课程页，等 SideBar（Plasmo Shadow DOM）挂载；
  3. 点「视频助手」= 开始刷课；点「解题助手」= 开始做题；
  4. 进度从 storage + Shadow DOM 文案里读，不依赖任何 HTTP 接口。

所有 DOM 操作都走 Shadow DOM 内部的元素引用，不靠坐标点击。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from playwright.async_api import Page

from .driver import sw_eval

# 插件设置键（@utils/storage 统一加 college_ai_ 前缀）
#
# 取值必须照抄插件自己的选项表，不能凭"1/0 开关"的直觉写：
#   jumpTypeArr      = [{"1":"完成后自动跳到下一节"}, {"2":"完成后暂停"}]
#   autoSubmitWorkArr= [{"auto":"是"}, {"normal":"否"}]      ← 不是 "1"/"0"
#   autoWorkArr      = [{"1":"是"}, {"2":"否"}]
#   rateArr          = ["1","1.25","1.5","1.75","2"]
# 证据：SideBar.d70b0916.js:82380
#   if (!r || "1" !== d.autoWork.value || "auto" !== d.autoSubmitWork.value
#       || "normal" === n || !aiStudyExamAllAnswered(B)) return "unsubmitted";
# 写错（例如 autoSubmitWork="1"）插件读出来既不是 "auto" 也不是 "normal"，
# 自动交卷分支永远判假 —— 整卷答完却停在原地。
SETTING_KEYS = {
    "autoWork": "1",          # 自动答题：1=是，2=否
    "autoSubmitWork": "auto",  # 自动提交：auto=是，normal=否
    "jumpVal": "1",           # 完成后自动跳到下一节：1=是，2=暂停
    "playBackRate": "1.5",    # 倍速（须命中 rateArr）
    "set_global_brush": "true",
    "brush_guide_show_count": "99",
}

# 用于判断 SideBar 是否已经挂载 / 有没有出现刷课工具
HOST_SELECTORS = ("plasmo-csui", "#plasmo-shadow-container", "[id^='plasmo-shadow']")

DUMP_JS = """(sels) => {
  const out = [];
  for (const sel of sels) {
    for (const h of document.querySelectorAll(sel)) {
      const root = h.shadowRoot || h;
      const tools = [];
      root.querySelectorAll('*').forEach(e => {
        const cls = (e.className && e.className.baseVal !== undefined ? e.className.baseVal : e.className) || '';
        if (typeof cls === 'string' && cls.includes('brush-class')) {
          tools.push({cls: cls.slice(0, 60), text: (e.innerText || '').trim().slice(0, 20)});
        }
      });
      out.push({
        sel, host: h.tagName,
        text: (root.innerText || '').replace(/\\s+/g, ' ').slice(0, 400),
        tools,
      });
    }
  }
  return out;
}"""

CLICK_TOOL_JS = """(sels) => {
  const name = "__NAME__";
  const norm = s => (s || '').replace(/\\s+/g, '');
  for (const sel of sels) {
    for (const h of document.querySelectorAll(sel)) {
      const root = h.shadowRoot || h;
      for (const e of root.querySelectorAll('[class*=brush-class]')) {
        if (norm(e.innerText).includes(name)) {
          e.click();
          return {ok: true, hit: norm(e.innerText).slice(0, 40)};
        }
      }
    }
  }
  return {ok: false};
}"""

READ_STATE_JS = """() => {
  const hosts = [...document.querySelectorAll('plasmo-csui, #plasmo-shadow-container')];
  const text = hosts.map(h => ((h.shadowRoot || h).innerText || '')).join(' ');
  return {text: text.replace(/\\s+/g, ' ').slice(0, 800), url: location.href};
}"""


async def seed_settings(slot: Any, extra: dict[str, str] | None = None) -> dict[str, str]:
    """把刷课偏好写进插件 storage。槽位没有 SW 时静默跳过。"""
    items = {f"college_ai_{k}": v for k, v in {**SETTING_KEYS, **(extra or {})}.items()}
    sw = slot.context.service_workers[0] if slot.context.service_workers else None
    if sw is None:
        return {}
    payload = json.dumps(items, ensure_ascii=False)
    try:
        await sw_eval(sw, f"chrome.storage.local.set({payload})")
        got = await sw_eval(sw, "chrome.storage.local.get(null)")
        return {k: v for k, v in (got or {}).items() if k.startswith("college_ai_")}
    except Exception:  # noqa: BLE001
        return {}


async def fake_login(slot: Any, uname: str = "brushctl", energy: int = 9999) -> dict[str, Any]:
    """让插件 UI 以为自己已登录（只用沙箱占位信息，不伪造真实账号）。"""
    user = {"vipStatus": 1, "uid": 1, "uname": uname, "avatar": "", "energy": energy, "isGuest": False}
    sw = slot.context.service_workers[0] if slot.context.service_workers else None
    if sw is None:
        return {"ok": False, "err": "no service worker"}
    try:
        items = {"college_ai_userInfo": json.dumps(user, ensure_ascii=False)}
        await sw_eval(sw, f"chrome.storage.local.set({json.dumps(items, ensure_ascii=False)})")
        back = await sw_eval(sw, "chrome.storage.local.get('college_ai_userInfo')")
        return {"ok": bool(back), "back": str(back)[:120]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "err": str(exc)[:160]}


async def wait_sidebar(page: Page, timeout_ms: int = 25_000) -> list[dict[str, Any]]:
    """等 SideBar 挂载，返回 dump 结果。"""
    deadline = asyncio.get_event_loop().time() + timeout_ms / 1000
    last: list[dict[str, Any]] = []
    while asyncio.get_event_loop().time() < deadline:
        try:
            last = await page.evaluate(DUMP_JS, list(HOST_SELECTORS))
        except Exception:  # noqa: BLE001
            last = []
        if last:
            return last
        await asyncio.sleep(1.0)
    return last


async def dump(page: Page) -> list[dict[str, Any]]:
    try:
        return await page.evaluate(DUMP_JS, list(HOST_SELECTORS))
    except Exception:  # noqa: BLE001
        return []


async def click_tool(page: Page, name: str) -> dict[str, Any]:
    """点 Shadow DOM 里的「视频助手 / 解题助手 / 托管」按钮。

    中文名在 JS 里用 \\uXXXX 转义传入，避免控制台/终端编码把参数搞坏。
    """
    needle = "".join(f"\\u{ord(c):04x}" for c in name)
    js = CLICK_TOOL_JS.replace("__NAME__", needle)
    try:
        return await page.evaluate(js, [list(HOST_SELECTORS)])
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "err": str(exc)[:120]}


async def read_state(page: Page) -> dict[str, Any]:
    try:
        return await page.evaluate(READ_STATE_JS)
    except Exception:  # noqa: BLE001
        return {"text": "", "url": ""}


async def open_sidebar(page: Page) -> dict[str, Any]:
    """有些页面面板是收起的：先点一下悬浮球（.plasmo-csui 根节点里的第一个可点元素）。"""
    js = """() => {
      const hosts = [...document.querySelectorAll('plasmo-csui, #plasmo-shadow-container')];
      for (const h of hosts) {
        const root = h.shadowRoot || h;
        const box = root.querySelector('[class*=ball], [class*=entry], [class*=launcher], [class*=float]');
        if (box) { box.click(); return {ok: true, cls: String(box.className).slice(0, 60)}; }
      }
      return {ok: false, hosts: hosts.length};
    }"""
    try:
        return await page.evaluate(js)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "err": str(exc)[:120]}


PROGRESS_KEYS = ("courseName", "courseList", "autoWork", "autoSubmitWork",
                 "playBackRate", "jumpVal", "set_global_brush")


async def read_progress(slot: Any) -> dict[str, Any]:
    """从插件 storage 读刷课相关状态（插件自己写进去的，比解析 DOM 稳）。"""
    sw = slot.context.service_workers[0] if slot.context.service_workers else None
    if sw is None:
        return {}
    try:
        got = await sw_eval(sw, "chrome.storage.local.get(null)") or {}
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, Any] = {}
    for k, v in got.items():
        short = k[len("college_ai_"):] if k.startswith("college_ai_") else k
        if short in PROGRESS_KEYS or "brush" in short.lower():
            out[short] = (str(v)[:160] if not isinstance(v, (int, float, bool)) else v)
    return out


async def tool_names(page: Page) -> list[str]:
    """列出 SideBar 里可点的刷课工具文案（已去重）。"""
    js = """() => {
      const out = new Set();
      for (const h of document.querySelectorAll('plasmo-csui, #plasmo-shadow-container')) {
        const root = h.shadowRoot || h;
        for (const e of root.querySelectorAll('[class*=brush-class]')) {
          const t = (e.innerText || '').replace(/\\s+/g, '');
          if (t) out.add(t.slice(0, 12));
        }
      }
      return [...out];
    }"""
    try:
        raw = await page.evaluate(js) or []
    except Exception:  # noqa: BLE001
        return []
    seen: list[str] = []
    for t in raw:
        half = t[: len(t) // 2] if len(t) % 2 == 0 and t[: len(t) // 2] == t[len(t) // 2:] else t
        if half not in seen:
            seen.append(half)
    return seen

# ---------------------------------------------------------------- 解题助手面板
#
# 工具条上的「解题助手」按钮（BRUSH_EXAM）只是个开关：点它只会把面板打开
# （`$(!0)`），真正开始整卷作答的是面板底部那颗 `.btn-item` —— 它的文案由
# ExamTestPanelStatus 决定：
#   未开始 -> "启动解题助手"
#   运行中 -> "结束运行解题助手"（同一个按钮，再点一下就是停）
# 面板挂在 `#dx-sibebar-container` 的 shadowRoot 里，不在 plasmo 宿主下，
# 所以前面 click_tool 那套选择器抓不到它，必须单独找。

SIDEBAR_HOST = "dx-sibebar-container"

PANEL_STATUS_JS = """() => {
  const host = document.getElementById("%s");
  const root = host && host.shadowRoot;
  if (!root) return {ok: false, why: "no-shadow-root"};
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const btns = [...root.querySelectorAll('.btn-item, .item-left, .btn-item')]
      .map(e => norm(e.innerText)).filter(Boolean);
  const body = norm(root.innerText || '');
  // 面板里的题号进度："1/20" 这种；以及结束态文案
  const m = body.match(/(\\d+)\\s*\\/\\s*(\\d+)/);
  return {
    ok: true,
    buttons: [...new Set(btns)].slice(0, 12),
    text: body.slice(0, 600),
    answered: m ? parseInt(m[1], 10) : null,
    total: m ? parseInt(m[2], 10) : null,
    running: body.includes("\u6b63\u5728\u8fd0\u884c\u4e2d") || body.includes("\u7ed3\u675f\u8fd0\u884c"),
    ended: body.includes("\u89e3\u9898\u52a9\u624b\u5df2\u5173\u95ed"),
  };
}""" % SIDEBAR_HOST

START_TEXT = "启动解题助手"
STOP_TEXT = "结束运行解题助手"


async def panel_status(page: Page) -> dict[str, Any]:
    """读解题助手面板当前状态（是否在跑、题号进度、按钮文案）。"""
    try:
        return await page.evaluate(PANEL_STATUS_JS)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "err": str(exc)[:120]}


async def press_start(page: Page, timeout_s: float = 15.0) -> dict[str, Any]:
    """点面板里的「启动解题助手」；已经在跑就不重复点（点下去会变成停止）。"""
    deadline = asyncio.get_event_loop().time() + timeout_s
    last: dict[str, Any] = {"ok": False, "why": "panel-not-found"}
    while asyncio.get_event_loop().time() < deadline:
        st = await panel_status(page)
        if not st.get("ok"):
            last = st
            await asyncio.sleep(1.0)
            continue
        buttons = st.get("buttons") or []
        if any(STOP_TEXT in b for b in buttons):
            return {"ok": True, "already": True, "buttons": buttons}
        if any(START_TEXT in b for b in buttons):
            js = """(name) => {
              const host = document.getElementById("%s");
              const root = host && host.shadowRoot;
              if (!root) return {ok: false, why: "no-shadow-root"};
              const norm = s => (s || '').replace(/\\s+/g, '');
              for (const e of root.querySelectorAll('*')) {
                if (e.children.length) continue;                 // 只认最内层文本节点
                const t = norm(e.innerText);
                if (!t.includes(name)) continue;
                const btn = e.closest('.btn-item, .item-left, .endstate-btn') || e;
                btn.click();
                return {ok: true, hit: t.slice(0, 30)};
              }
              return {ok: false, why: "button-not-found"};
            }""" % SIDEBAR_HOST
            try:
                r = await page.evaluate(js, START_TEXT)
            except Exception as exc:  # noqa: BLE001
                r = {"ok": False, "err": str(exc)[:120]}
            if r.get("ok"):
                return {**r, "already": False, "buttons": buttons}
            last = r
        else:
            last = {"ok": False, "why": "no-start-button", "buttons": buttons}
        await asyncio.sleep(1.0)
    return last
