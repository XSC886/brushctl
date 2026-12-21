"""学习通「视频中途弹题」（videoquiz）作答器。

为什么需要它
------------
学习通 2026 版的视频任务点会在播放过程中弹出小测验（`.ans-videoquiz`），
不答完就不给继续播。`farm/video.py` 的 `watch()` 若把「视频被暂停」一律当成
卡顿、只是反复 `play()`，就会卡在这里：

    if st["paused"] and not st["ended"]:
        stalls += 1
        last_play = await ensure_playing(target, rate)

弹题期间播放器是被平台自己暂停的，`play()` 立刻又被打回去，于是每节都卡在弹题
处，`stall_timeout`（45 秒）一到就 `media playback stalled`，整节白跑。这就是
「刷课效果不理想」在视频侧的直接原因。

插件自己的实现（SideBar 里的 E/S/C 三个函数）是完整的：抓题 → 截图 → 问接口 →
点选项 → 点提交 → 等弹层消失。这里把它按 Python + Playwright 复刻，接口调用复用
`answer.solve_questions()`，所以号池、换号、额度打光降级这些逻辑完全共享。

DOM 事实（全部实测于插件源码 SideBar.d70b0916.js:199660-199900）
---------------------------------------------------------------
    .ans-videoquiz .tkTopic         题干容器（含 <img> 就说明是图片题）
    .tkTopic_title                  题型中文名：「单选题 / 多选题 / 判断题」
    .ans-videoquiz-opt              选项，innerText 形如 "A、xxx"
    .ans-videoquiz-opt [name=ans-videoquiz-opt]   真正的 input，click 它才会改状态
    #videoquiz-submit               提交
    #videoquiz-continue             答完/答错后的「继续」链接（有时取代 submit）
    #knowledgeBack                  「返回知识点」
    #spanNotBackPoint / #spanNot    答错标记（出现即说明这次答错了）

可见性判定必须是「逐级 getComputedStyle + 尺寸」全套，不能用 offsetParent：
插件的 B() 就是这么写的，学习通把弹题放在 `content-visibility:hidden` 的容器里
时，只看 display 会误判成立。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Callable

from playwright.async_api import Frame

from . import answer as answer_mod

# 弹题区域可见性 + 抓题一次搞定。返回 None 表示当前没有弹题。
PROBE_JS = r"""() => {
  const vis = el => {
    if (!el) return false;
    const w = el.ownerDocument && el.ownerDocument.defaultView;
    if (!w) return false;
    for (let n = el; n; n = n.parentElement) {
      const s = w.getComputedStyle(n);
      if (s.display === 'none' || s.visibility === 'hidden' || s.visibility === 'collapse'
          || s.opacity === '0' || s.getPropertyValue('content-visibility') === 'hidden') {
        return false;
      }
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const topic = document.querySelector('.ans-videoquiz .tkTopic');
  if (!vis(topic)) return null;
  const opts = Array.from(document.getElementsByClassName('ans-videoquiz-opt'));
  const titleEl = document.getElementsByClassName('tkTopic_title')[0];
  const sub = document.getElementById('videoquiz-submit');
  const cont = document.getElementById('videoquiz-continue');
  const back = document.getElementById('knowledgeBack');
  const text = (topic.innerText || '').replace(/\s+/g, ' ').trim();
  const list = opts.map((el, i) => {
    const raw = (el.innerText || '').replace(/\s+/g, ' ').trim();
    const m = raw.match(/^([A-Za-z])[\s\u3001\uff0c,\uff1a:]+/);
    return {letter: m ? m[1].toUpperCase() : String.fromCharCode(65 + i), text: raw};
  });
  return {
    text,
    options: list,
    title: (titleEl ? titleEl.innerText : '').trim(),
    has_img: !!topic.querySelector('img'),
    submit_visible: vis(sub) && !sub.hasAttribute('disabled')
                    && sub.getAttribute('aria-disabled') !== 'true',
    continue_visible: vis(cont),
    knowledge_back: vis(back),
    wrong: vis(document.getElementById('spanNotBackPoint'))
           || vis(document.getElementById('spanNot')),
    sig: JSON.stringify([text, list.map(o => o.text)])
  };
}"""

# 勾选 + 提交。plan = {letters:"B", multiple:false, text:"选项原文兜底"}
ANSWER_JS = r"""(plan) => {
  const opts = Array.from(document.getElementsByClassName('ans-videoquiz-opt'));
  const sub = document.getElementById('videoquiz-submit');
  if (!opts.length) return {ok: false, err: '弹题选项为空'};
  if (!sub) return {ok: false, err: '找不到 #videoquiz-submit'};
  const letterOf = el => {
    const raw = (el.innerText || '').replace(/\s+/g, ' ').trim();
    const m = raw.match(/^([A-Za-z])[\s\u3001\uff0c,\uff1a:]+/);
    return m ? m[1].toUpperCase() : '';
  };
  const letters = String(plan.letters || '').toUpperCase().replace(/[^A-Z]/g, '').split('');
  const clicked = [];
  if (plan.multiple) {
    opts.forEach(el => {
      const box = el.querySelector('[name="ans-videoquiz-opt"]');
      if (!box) return;
      const want = letters.includes(letterOf(el));
      if (want && !box.checked) { box.click(); clicked.push(letterOf(el)); }
      else if (!want && box.checked) { box.click(); }
    });
  } else {
    let target = letters.length ? opts.find(el => letterOf(el) === letters[0]) : null;
    if (!target && plan.text) {
      const t = String(plan.text).trim().slice(0, 10);
      target = opts.find(el => (el.innerText || '').replace(/\s+/g, ' ').includes(t));
    }
    if (!target) return {ok: false, err: '没有匹配到选项', letters: letters.join('')};
    const box = target.querySelector('[name="ans-videoquiz-opt"]') || target;
    box.click();
    clicked.push(letterOf(target));
  }
  sub.click();
  return {ok: true, clicked};
}"""

# 点「继续 / 返回知识点」，两个都在就按插件的优先级走。
CONTINUE_JS = r"""() => {
  const vis = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden';
  };
  const cont = document.getElementById('videoquiz-continue');
  const back = document.getElementById('knowledgeBack');
  if (vis(cont)) { cont.removeAttribute('href'); cont.click(); return 'continue'; }
  if (vis(back)) { back.removeAttribute('href'); back.click(); return 'knowledge_back'; }
  return '';
}"""


@dataclass
class _VQ:
    """喂给 answer.solve_questions 的壳子。

    solve_questions 只读 q.qtype / q.stem / q.options，而且我们所有字段都通过
    overrides 给全，所以这里不需要真结构。qtype 固定 0（选择题语义）——
    判断题的选项也是 A/B，走 letter_of() 是对的。
    """
    qtype: int = 0
    stem: str = ""
    options: list[dict] = field(default_factory=list)


async def probe(frame: Frame) -> dict[str, Any] | None:
    """当前有没有弹题；有就返回题干/选项/可见性快照。"""
    try:
        return await asyncio.wait_for(frame.evaluate(PROBE_JS), timeout=8)
    except Exception:  # noqa: BLE001 frame 正在重载时 evaluate 会抛，当"没有弹题"
        return None


async def grab_image(frame: Frame) -> bytes | None:
    """给图片题截一张 JPEG（对应插件的 html2canvas → toDataURL('image/jpeg', .8)）。"""
    try:
        loc = frame.locator(".ans-videoquiz").first
        return await asyncio.wait_for(loc.screenshot(type="jpeg", quality=80), timeout=15)
    except Exception:  # noqa: BLE001
        return None


async def click_continue(frame: Frame) -> str:
    try:
        return await asyncio.wait_for(frame.evaluate(CONTINUE_JS), timeout=8) or ""
    except Exception:  # noqa: BLE001
        return ""


async def submit_plan(frame: Frame, letters: str, multiple: bool,
                      fallback_text: str = "") -> dict[str, Any]:
    plan = {"letters": letters, "multiple": bool(multiple), "text": fallback_text}
    try:
        return await asyncio.wait_for(frame.evaluate(ANSWER_JS, plan), timeout=10) or {}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "err": f"{type(exc).__name__}: {exc}"[:140]}


async def wait_gone(frame: Frame, sig: str, timeout_s: float = 30.0,
                    poll: float = 1.0) -> dict[str, Any]:
    """提交后盯着弹层：消失=答对；换题=下一题；出现答错标记=要重答。"""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_s
    saw_wrong = False
    while loop.time() < deadline:
        snap = await probe(frame)
        if snap is None:
            return {"status": "correct", "reason": "弹层已消失"}
        if snap.get("sig") != sig:
            return {"status": "next_question", "reason": "题干变了"}
        if snap.get("continue_visible"):
            who = await click_continue(frame)
            return {"status": "continued", "reason": f"点了 {who or '继续'}"}
        if snap.get("wrong"):
            saw_wrong = True
        if saw_wrong and snap.get("submit_visible"):
            return {"status": "retry", "reason": "出现答错标记且仍可提交"}
        if snap.get("knowledge_back"):
            who = await click_continue(frame)
            return {"status": "continued", "reason": f"点了 {who or 'knowledgeBack'}"}
        await asyncio.sleep(poll)
    return {"status": "timeout", "reason": f"{timeout_s:.0f}s 内弹层没变化"}


async def answer_one(frame: Frame, course_name: str = "", course_ext: str = "",
                     chapter: str = "", excise_url: str = "",
                     max_retry: int = 2, timeout_s: float = 30.0,
                     on_log: Callable[[str], None] | None = None,
                     ) -> dict[str, Any]:
    """完整作答一轮：抓题 → 问接口（走号池）→ 勾选提交 → 等结果。

    答错会带着 historyResult 重问（让后端别重复同一个错答案），最多 max_retry 次。
    """
    def say(msg: str) -> None:
        if on_log:
            on_log(msg)

    snap = await probe(frame)
    if snap is None:
        return {"status": "no_quiz", "reason": "当前没有弹题"}
    if snap.get("continue_visible"):
        who = await click_continue(frame)
        return {"status": "continued", "reason": f"只看到「继续」({who})"}
    if not snap.get("submit_visible"):
        return {"status": "skip", "reason": "提交键不可点"}

    title = snap.get("title") or ""
    multiple = "多选" in title
    history: list[str] = []
    last: dict[str, Any] = {}

    for attempt in range(1, max_retry + 2):
        cur = snap if attempt == 1 else await probe(frame)
        if cur is None:
            return {"status": "correct", "reason": "弹层已消失", "attempts": attempt - 1}
        if cur.get("sig") != snap.get("sig"):
            return {"status": "next_question", "reason": "题干变了", "attempts": attempt - 1}

        img = await grab_image(frame) if cur.get("has_img") else None
        overrides = {
            1: {
                "questionText": cur.get("text") or "",
                "options": [{"key": o["letter"], "value": o["text"]}
                            for o in cur.get("options") or []],
                "questionType": title or "单选题",
                "questionFrom": "video",
                "llmType": "img" if img else "",
                "exciseUrl": excise_url,
                "courseName": course_name,
                "courseId": str(course_ext),
                "chapterName": chapter,
                "historyResult": "\n".join(history),
            }
        }
        say(f"弹题[{title or '单选'}] {cur.get('text', '')[:40]}…"
            f"（{'图片题' if img else '文本'}，第 {attempt} 次）")
        try:
            got = await answer_mod.solve_questions(
                frame, [_VQ()], course_name=course_name, course_ext=course_ext,
                chapter=chapter, images={1: img} if img else None,
                overrides=overrides, on_log=say)
        except Exception as exc:  # noqa: BLE001 号池空/接口错都算这题没答成
            return {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"[:160],
                    "attempts": attempt}
        letters = str(got.get(1) or "").strip()
        if not letters:
            return {"status": "failed", "reason": "接口没给答案", "attempts": attempt}

        clicked = await submit_plan(frame, letters, multiple)
        say(f"提交 {letters} → {clicked}")
        if not clicked.get("ok"):
            return {"status": "failed", "reason": clicked.get("err") or "勾选失败",
                    "attempts": attempt, "clicked": clicked}
        last = await wait_gone(frame, cur.get("sig") or "", timeout_s=timeout_s)
        last["attempts"] = attempt
        last["letters"] = letters
        if last.get("status") != "retry":
            return last
        history.append(letters)
        say(f"答错被退回（{last.get('reason')}），带着 historyResult 重问")

    return last or {"status": "failed", "reason": "重试用尽"}


def make_hook(frame_of: Callable[[], Any], course_name: str = "",
              course_ext: str = "", chapter: str = "",
              excise_url: str = "", on_log: Callable[[str], None] | None = None,
              max_rounds: int = 40):
    """给 video.watch() 用的回调：视频一被暂停就先看看是不是弹题。

    frame_of 是个无参可调用，返回当前视频 Frame（平台重载 iframe 后要能拿到新的）。
    """
    state = {"rounds": 0, "answered": 0, "miss": 0}

    async def hook(_frame: Frame) -> dict[str, Any]:
        fr = frame_of()
        if fr is None:
            return {"status": "no_frame"}
        # 只有真的弹出题了才消耗轮次；绝大多数暂停是缓冲/失焦，
        # 那种情况不该把 max_rounds 烧光（否则一节课的配额几分钟就用完）。
        snap = await probe(fr)
        if snap is None:
            state["miss"] += 1
            return {"status": "no_quiz"}
        if state["rounds"] >= max_rounds:
            return {"status": "give_up",
                    "reason": f"同一节弹题超过 {max_rounds} 次，交给下一轮重开"}
        state["rounds"] += 1
        r = await answer_one(fr, course_name=course_name, course_ext=course_ext,
                             chapter=chapter, excise_url=excise_url or fr.url,
                             on_log=on_log)
        if r.get("status") in ("correct", "continued", "next_question"):
            state["answered"] += 1
            state["miss"] = 0
        return r

    hook.state = state  # type: ignore[attr-defined]
    return hook
