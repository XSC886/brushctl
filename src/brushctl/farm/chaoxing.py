"""学习通（超星）页面操作层：找课程 → 进课程 → 点章节 → 打开某一节。

2026 版学习通的真实路径（实测）
--------------------------------
1. 课程列表：`https://mooc1.chaoxing.com/visit/interaction`
   每张课程卡片里都有一个
   `mooc1.chaoxing.com/mooc-ans/visit/stucoursemiddle?courseid=..&clazzid=..&cpi=..&ismooc2=1&v=2`
   的链接；点进去会 302 到 `mooc2-ans.chaoxing.com/mooc2-ans/mycourse/stu?...&enc=..`。
2. 课程页左栏「章节」→ iframe `frame_content-zj`（
   `mooc2-ans.chaoxing.com/mooc2-ans/mycourse/studentcourse?...`）里是目录树。
3. 目录里每个 `div.chapter_item` 带 `onclick="toOld(courseId, chapterId, clazzId, 0)"`；
   调用它会把父页面导航到
   `mooc1.chaoxing.com/mycourse/studentstudy?chapterId=..&courseId=..&clazzid=..&enc=..`
   并把内容装进 `mooc-ans/knowledge/cards` + `ananas/modules/video` 两个 iframe。
   ——*只有*由 toOld 生成的 enc 才有效，自己拼 `enc=` 会得到「enc校验失败」。
"""
from __future__ import annotations

import asyncio
import re
from typing import Any

from playwright.async_api import Page

COURSES_URL = "https://mooc1.chaoxing.com/visit/interaction"
CLOSED_MARKS = ("课程已结束", "已结束", "课程已关闭", "已结课")


async def discover_courses(page: Page) -> list[dict[str, Any]]:
    """课程页里所有「进入课程」链接，带 courseId / clazzid / cpi / closed。

    已结课的卡片整块文本以「课程已结束」开头（实测 `li.course.clearfix`），
    这里把标记从名字里摘掉，并置 closed=True —— 界面上默认不显示这些课。
    """
    from urllib.parse import parse_qs, urlparse

    await _goto(page, COURSES_URL)
    # 课程卡是异步渲染的：连续两次数量一致就认为加载完（一般 0.6~1.5 秒）
    prev, same = -1, 0
    for _ in range(40):
        try:
            n = await asyncio.wait_for(page.evaluate(
                "() => document.querySelectorAll('a[href*=stucoursemiddle]').length"), 8)
        except Exception:  # noqa: BLE001
            n = 0
        if n and n == prev:
            same += 1
            if same >= 2:
                break
        else:
            same = 0
        prev = n
        await asyncio.sleep(0.25)
    try:
        cards = await asyncio.wait_for(page.evaluate(r"""() =>
          Array.from(document.querySelectorAll('a[href*=stucoursemiddle]'), a => {
            const card = a.closest('li[courseid], .course') || a.closest('li') || a;
            const text = card.innerText || '';
            const title = card.querySelector('.course-name, h3, .title');
            const job = text.match(/任务点进度\s*[:：]?\s*(\d+)\s*\/\s*(\d+)/);
            return [a.href, text, title?.innerText || '', job && job.slice(1)];
          })"""), 15)
    except Exception:  # noqa: BLE001
        return []
    out, seen = [], set()
    for h, raw, title, job in cards:
        q = parse_qs(urlparse(h).query)
        cid, clz = (q.get("courseid") or [""])[0], (q.get("clazzid") or [""])[0]
        if not cid or (cid, clz) in seen:
            continue
        seen.add((cid, clz))
        text = ' '.join((title or raw).split())
        closed = any(m in raw for m in CLOSED_MARKS)
        if not title:
            text = re.sub(r'任务点进度\s*[:：]?\s*\d+\s*/\s*\d+(?:\s*\d+%)?', '', text)
        for m in CLOSED_MARKS:
            text = text.replace(m, "")
        out.append({"name": text.strip()[:60], "url": h, "courseId": cid, "clazzid": clz,
                    "cpi": (q.get("cpi") or [""])[0], "closed": closed})
        if job:
            done, total = map(int, job)
            if done <= total:
                out[-1].update(job_done=done, job_total=total, job_scanned=1,
                               job_percent=round(done * 100 / total) if total else 0)
    return out


# ---------------------------------------------------------------- 任务点进度
#
# 学习通**自带**一份「任务点进度」：`mooc2-ans` 的课程页里，每张课程卡下面
# 就写着 `任务点进度: 23/71 32%`（实测 2026-12-09）。这比自己一节点一节点
# 去数准得多 —— 它是服务端按整门课统计的。
#
# 所以扫描课程时顺手把这个数值抓下来，直接显示在课程列表里，不用等刷一遍才知道。
PROGRESS_URL = ("https://mooc2-ans.chaoxing.com/mooc2-ans/visit/interaction"
                "?moocDomain=https://mooc1.chaoxing.com/mooc-ans")

# 一张课程卡：`.course.clearfix.learnCourse.stu_<clazzid>`，
# 底部 `.btm-cover` 里是 `任务点进度: 23/71 32%`。
COURSE_PROGRESS_JS = r"""() => {
  const norm = s => (s || '').replace(/\s+/g, ' ').trim();
  const out = [];
  for (const c of document.querySelectorAll('.course.clearfix, li.course')) {
    const cls = (c.className || '').toString();
    // 卡片的 class 里带 clazzid：stu_158069544
    const m = cls.match(/stu_(\d+)/);
    const txt = norm(c.innerText);
    // 「任务点进度: 23/71」——分子的冒号可能是全角
    const job = txt.match(/任务点进度[:：]?\s*(\d+)\s*\/\s*(\d+)/);
    const pct = txt.match(/(\d{1,3})\s*%/);
    // 课程名：卡片里 `.course-name` 之类，退一步用整段文本
    const nameEl = c.querySelector('.course-name, .clearfix .fl, h3, .title');
    out.push({
      clazzid: m ? m[1] : '',
      text: txt.slice(0, 200),
      name: norm(nameEl ? nameEl.innerText : '').slice(0, 60),
      done: job ? Number(job[1]) : null,
      total: job ? Number(job[2]) : null,
      percent: pct ? Number(pct[1]) : (job && Number(job[2])
                 ? Math.round(Number(job[1]) * 100 / Number(job[2])) : null),
    });
  }
  return out;
}"""


async def course_progress(page: Page) -> dict[str, dict[str, Any]]:
    """从 `mooc2-ans` 课程页抓「每门课的任务点进度」。

    返回 `{clazzid: {done, total, percent, name}}`。clazzid 是课程卡 class 里的
    `stu_<clazzid>`，与 `discover_courses()` 拿到的 `clazzid` 能对上。

    失败返回空 dict —— 进度只是展示用，抓不到不该让整次扫描失败。
    """
    try:
        await _goto(page, PROGRESS_URL)
    except Exception:  # noqa: BLE001
        return {}
    # 卡片是异步渲染的：等「任务点进度」出现（最多 12 秒）
    for _ in range(48):
        try:
            n = await asyncio.wait_for(page.evaluate(
                "() => document.querySelectorAll('.course').length"), 6)
        except Exception:  # noqa: BLE001
            n = 0
        if n:
            break
        await asyncio.sleep(0.25)
    try:
        rows = await asyncio.wait_for(page.evaluate(COURSE_PROGRESS_JS), 15)
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, dict[str, Any]] = {}
    for r in rows or []:
        cid = str(r.get("clazzid") or "")
        if not cid:
            continue
        # ⚠️ 只收**真的读到数字**的。页面上只有一部分课程卡渲染
        # `任务点进度: 23/71`（实测 42 张卡里 8 张），其余卡片的 innerText
        # 里根本没有这行 —— 那时 `done/total` 都是 None。如果把 None 也塞进
        # 字典，调用方会以为「这门课有进度但是 0」，进而把库里的真值覆盖掉。
        total = r.get("total")
        done = r.get("done")
        if not isinstance(total, int) or not isinstance(done, int) or not 0 <= done <= total:
            continue
        out[cid] = {'done': done, 'total': total,
                    'percent': round(done * 100 / total) if total else 0,
                    'name': r.get('name') or ''}
    return out


# ---------------------------------------------------------------- 新版总课程页
#
# 「打开浏览器」打开的 `https://mooc1.chaoxing.com/visit/interaction` 是旧版
# 课程页；点页面上的「体验新版」会跳到 `mooc2-ans.chaoxing.com/.../visit/interaction`
# （即下面的 COURSE_LIST_URL / PROGRESS_URL）。新版页上每张
# `.course.clearfix.learnCourse` 卡片直接带：
#   * 隐藏域 `.clazzId` / `.courseId` / `.curPersonId`(=cpi)
#   * 课程名 `.course-name`、教师 `.course-info p.color3`
#   * 任务点进度 `.btm-cover .fl.l-txt`「任务点进度: 70/71」+ `.bar-tip`「98%」
# 页面自己还会发一次 `GET /mooc2-ans/mycourse/stu-job-info?clazzPersonStr=clazz_cpi,...`
# 批量取回每门课的 {jobFinishCount, jobCount, jobRate}，没返回的未结课课程
# 就是平台侧没有任务点。
#
# 2026-12-22 实测：用库里的 Cookie 在全新 profile 直接打开
# COURSE_LIST_URL 就能看到新版页，不必先点旧页的「体验新版」。新版状态不是
# 账号级的，而是浏览器里 `.chaoxing.com` 的 `tl=1` Cookie（打开一次新版页
# 就会自动写上）；所以扫描直接进新版地址即可，不依赖账号之前是否点过。
COURSE_LIST_URL = PROGRESS_URL

COURSE_LIST_JS = r"""() => {
  const norm = s => (s || '').replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').trim();
  const cards = [...document.querySelectorAll('.course.clearfix, li.course')];
  const out = [];
  for (const c of cards) {
    const val = sel => { const e = c.querySelector(sel); return e ? (e.value || '').trim() : ''; };
    const link = c.querySelector('a[href*=stucoursemiddle]');
    const href = link ? link.href : '';
    let q = {};
    try {
      const u = new URL(href, location.href);
      u.searchParams.forEach((v, k) => { q[k.toLowerCase()] = v; });
    } catch (e) {}
    const cls = String(c.className || '');
    const clazzid = val('input.clazzId') || q.clazzid || (cls.match(/stu_(\d+)/) || [])[1] || '';
    const courseId = val('input.courseId') || q.courseid || '';
    const cpi = val('input.curPersonId') || q.cpi || '';
    const nameEl = c.querySelector('.course-name');
    const name = norm(nameEl ? (nameEl.getAttribute('title') || nameEl.innerText) : '');
    const teacherEl = c.querySelector('.course-info p.color3');
    const teacher = norm(teacherEl ? (teacherEl.getAttribute('title') || teacherEl.innerText) : '');
    // 已结束课程在 `#isState` 区块里（不在 stu-job-info 的查询名单中）
    const closed = !!c.closest('#isState') || !!c.querySelector('.not-open-tip')
      || /课程已结束/.test(c.innerText || '');
    const progEl = c.querySelector('.btm-cover .fl.l-txt');
    const pm = progEl ? (progEl.innerText || '').match(/任务点进度\s*[:：]?\s*(\d+)\s*\/\s*(\d+)/) : null;
    const pctEl = c.querySelector('.bar-tip');
    const pctM = pctEl ? (pctEl.innerText || '').match(/(\d{1,3})\s*%/) : null;
    out.push({
      courseId, clazzid, cpi, name, teacher, url: href, closed,
      done: pm ? Number(pm[1]) : null,
      total: pm ? Number(pm[2]) : null,
      percent: pctM ? Number(pctM[1]) : (pm && Number(pm[2])
        ? Math.round(Number(pm[1]) * 100 / Number(pm[2])) : null),
    });
  }
  return out;
}"""

FETCH_JOB_INFO_JS = r"""async (pairs) => {
  const url = '/mooc2-ans/mycourse/stu-job-info?clazzPersonStr=' + encodeURIComponent(pairs);
  try {
    const r = await fetch(url, {credentials: 'include',
                                headers: {'X-Requested-With': 'XMLHttpRequest'}});
    const text = await r.text();
    let js = null;
    try { js = JSON.parse(text); } catch (e) {}
    return {status: r.status, json: js, text: text.slice(0, 200)};
  } catch (e) {
    return {status: 0, json: null, text: String(e).slice(0, 200)};
  }
}"""


async def course_list_cards(page: Page, timeout_s: float = 20.0) -> list[dict[str, Any]]:
    """等新版总课程页的课程卡渲染出来并解析。

    课程卡由页面异步 POST `/mooc2-ans/visit/courselistdata` 渲染，所以要轮询等
    `.course` 出现。如果页面停在旧版（只有「体验新版」链接），点一下再等。
    """
    loop = asyncio.get_event_loop()
    deadline = loop.time() + max(0.0, float(timeout_s))
    tried_old = False
    cards: list[dict[str, Any]] = []
    while True:
        try:
            cards = await asyncio.wait_for(page.evaluate(COURSE_LIST_JS), 10) or []
        except Exception:  # noqa: BLE001 页面还在导航
            cards = []
        if cards:
            return cards
        if not tried_old:
            try:
                if await page.locator("a.experience").count():
                    tried_old = True
                    await page.locator("a.experience").first.click()
            except Exception:  # noqa: BLE001
                pass
        if loop.time() >= deadline:
            return cards
        await asyncio.sleep(0.5)


def merge_course_progress(cards: list[dict[str, Any]],
                          jobs: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """把课程卡与 stu-job-info 的进度合并成 save_courses 用的条目。

    * 未结课卡片：在 jobs 里 → 用平台返回的完成数；不在 → 平台侧没有任务点
      （job_scanned=1, 0/0，不能留成「未扫描」）。
    * 已结束卡片：列表页不查它的进度，job_scanned=0 —— `save_courses` 的
      UPSERT 只在 job_scanned=1 时覆盖进度，库里已有的值会被保留。
    """
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for c in cards:
        course_id = str(c.get("courseId") or "")
        clazzid = str(c.get("clazzid") or "")
        if not course_id and not clazzid:
            continue
        key = (course_id, clazzid)
        if key in seen:
            continue
        seen.add(key)
        item: dict[str, Any] = {
            "courseId": course_id,
            "clazzid": clazzid,
            "cpi": str(c.get("cpi") or ""),
            "name": c.get("name") or "",
            "teacher": c.get("teacher") or "",
            "url": c.get("url") or "",
            "closed": bool(c.get("closed")),
        }
        if item["closed"]:
            item["job_scanned"] = 0
        else:
            job = jobs.get(clazzid)
            if job is not None:
                item.update(job_done=int(job.get("done") or 0),
                            job_total=int(job.get("total") or 0),
                            job_percent=int(job.get("percent") or 0),
                            job_scanned=1)
            else:
                item.update(job_done=0, job_total=0, job_percent=0, job_scanned=1)
        items.append(item)
    return items


async def course_list(page: Page, on_log=None, timeout_s: float = 20.0
                      ) -> list[dict[str, Any]]:
    """新版总课程页 → 全部课程 + 任务点进度（`scan.save_courses` 可直接用）。

    不再逐门打开课程页、也不读作业/考试。任务点进度来自页面自己的批量接口
    `stu-job-info`：用当前页的 Cookie 在页面上下文里 fetch，结果比等渲染稳。
    """
    cards = await course_list_cards(page, timeout_s=timeout_s)
    if not cards:
        return []
    if on_log:
        on_log(f"课程卡 {len(cards)} 张，读取任务点进度…")
    pairs = ",".join(
        f"{c['clazzid']}_{c['cpi']}" for c in cards
        if not c.get("closed") and c.get("clazzid") and c.get("cpi"))
    jobs: dict[str, dict[str, Any]] = {}
    if pairs:
        res = await asyncio.wait_for(page.evaluate(FETCH_JOB_INFO_JS, pairs), 20)
        status = int((res or {}).get("status") or 0)
        js = (res or {}).get("json")
        if status != 200 or not isinstance(js, dict) or not js.get("status"):
            detail = ((res or {}).get("text") or "")[:120]
            raise RuntimeError(f"读取任务点进度失败（HTTP {status}）{detail}")
        for j in js.get("jobArray") or []:
            cid = str(j.get("clazzId") or "")
            if not cid:
                continue
            total = int(j.get("jobCount") or 0)
            done = int(j.get("jobFinishCount") or 0)
            rate = j.get("jobRate")
            try:
                pct = (int(round(float(rate))) if rate is not None
                       else (round(done * 100 / total) if total else 0))
            except (TypeError, ValueError):
                pct = round(done * 100 / total) if total else 0
            jobs[cid] = {"done": done, "total": total, "percent": pct}
    if on_log:
        on_log(f"任务点进度返回 {len(jobs)} 门")
    return merge_course_progress(cards, jobs)


# 目录页顶部的任务点统计：`已完成任务点: 89/112`。
#
# 这是**平台自己算的**，与课程列表页那行 `任务点进度: 23/71` 是同一份数据，
# 但这里**每门课都有**（实测 42 门里 42 门都能读到，列表页只有 8 门渲染）。
# 实测对比：国家安全教育 这里 89/112、用户截图 89/112 —— 完全一致。
JOB_STAT_JS = r"""() => {
  const t = (document.body ? document.body.innerText : '').replace(/\s+/g, ' ');
  const m = t.match(/已完成任务点[:：]\s*(\d+)\s*\/\s*(\d+)/);
  if (!m) return null;
  return {done: Number(m[1]), total: Number(m[2])};
}"""


async def catalog_job_stat(page: Page) -> dict[str, int] | None:
    """从目录 frame 顶部读「已完成任务点: X/Y」。

    返回 `{done, total}`；读不到返回 None（绝不返回 {0,0} —— 那会把
    「没读到」误当成「这门课 0 个任务点」）。
    """
    zj = catalog_frame(page)
    if zj is None:
        return None
    try:
        r = await asyncio.wait_for(zj.evaluate(JOB_STAT_JS), 10)
    except Exception:  # noqa: BLE001  目录正在重渲染
        return None
    if not isinstance(r, dict):
        return None
    total = r.get("total")
    done = r.get("done")
    if not isinstance(total, int) or not isinstance(done, int):
        return None
    # `0/0` 是**真实结论**（这门课平台侧没有任务点：老师只建了空目录，
    # 或课程已归档）。要如实返回，让界面显示「无任务点」而不是「-」——
    # 后者会让人以为"还没扫到"，反复点扫描。
    return {"done": done, "total": total}


async def _wait_frame(page: Page, hint: str, timeout_s: float = 15.0):
    """等某个 iframe 出现（250ms 一轮，见到就返回，不做无脑 sleep）。"""
    deadline = timeout_s
    while deadline > 0:
        f = next((x for x in page.frames if hint in x.url), None)
        if f is not None:
            return f
        await asyncio.sleep(0.25)
        deadline -= 0.25
    return None


async def _wait_js(page: Page, js: str, timeout_s: float = 15.0) -> bool:
    """等页面里某个条件成立（js 返回 truthy）。"""
    left = timeout_s
    while left > 0:
        try:
            if await page.evaluate(js):
                return True
        except Exception:  # noqa: BLE001  导航中会抛，忽略继续等
            pass
        await asyncio.sleep(0.25)
        left -= 0.25
    return False


def _url_course_id(url: str) -> str:
    """从 URL query 里取 courseid（没有就返回空串）。

    为什么不用 `cid in page.url` 这种子串判断：`courseId=1234` 会命中
    `courseId=12345`，于是「已经在 1234 里」被误判成真，脚本接着拿上一门课的
    目录当这一门的 —— 现象是「明明选了 A 课，日志里在刷 B 课」。
    """
    from urllib.parse import parse_qs, urlsplit

    query = {k.lower(): v[0] for k, v in parse_qs(urlsplit(url or "").query).items()}
    return query.get("courseid") or query.get("course_id") or ""


async def _goto(page: Page, url: str, *, tries: int = 2,
                timeout_ms: int = 60_000) -> bool:
    """`page.goto` 带一次重试。

    实测 `mooc-ans/visit/stucoursemiddle?...` 偶发 60 秒不返回（学习通那个
    302 链在慢的时候就卡住），一次就给整门课判 `TimeoutError` 并让出任务 ——
    而重试一次基本都能过。`net::ERR_ABORTED` 也可能出现在 302 中途，同样重试。
    """
    last: Exception | None = None
    for i in range(max(1, tries)):
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            return True
        except Exception as exc:  # noqa: BLE001  导航超时/中断都值得再试一次
            last = exc
            if i + 1 >= tries:
                break
            await asyncio.sleep(3.0)
    if last is not None:
        raise last
    return False


async def open_course(page: Page, course: dict[str, Any], tab: str = "章节",
                      force: bool = False, goto_timeout_ms: int = 60_000,
                      goto_tries: int = 2) -> None:
    """进课程并切到「章节」页（目录树在 frame_content-zj 里）。

    只在「拿到目录 iframe」时才算完成，不再固定睡 6+6 秒：
    实测正常情况 2~4 秒就绪，慢的时候最多等 15 秒。

    `goto_timeout_ms` / `goto_tries`：导航超时与重试次数。默认 60s × 2 次
    （学习通 302 链偶发卡死，重试一次基本能过）。**扫题要调小**：那一步只是
    「目录失效了重载一次」，卡 120 秒不如直接跳过这一节 —— 实测一门 34 节的课
    就因为一次 60 秒超时 + 一次重试，白耗 2 分钟。

    `force=True` 强制重新导航：交完章节测验后必须用，否则「已经在这门课里」
    的短路会返回，读到的是**交卷前**那份缓存目录 —— 实测就是这里让「测验交了
    但目录仍有 1 个待完成任务点」变成假警报，下一轮又把同一节重刷一遍。
    """
    cid = str(course.get("courseId") or course.get("ext_id") or "")
    # 已经在这门课里了，别重复导航（必须确认是「这一门」，不然会读到上一门）
    if (not force and cid and _url_course_id(page.url) == cid
            and catalog_frame(page) is not None):
        return
    await _goto(page, course["url"], tries=goto_tries, timeout_ms=goto_timeout_ms)
    if catalog_frame(page) is None:
        try:
            await page.click(f"text={tab}", timeout=8_000)
        except Exception:  # noqa: BLE001  可能已经在章节页，点不到就算了
            pass
    zj = await _wait_frame(page, "mycourse/studentcourse", 10)
    if zj is not None:
        await _wait_js(zj, "() => !!document.querySelector('.chapter_item[onclick*=toOld]')", 6)


def catalog_frame(page: Page):
    """目录 iframe。**只在目录页存在**：打开某一节之后父页面导航到
    `studentstudy`，目录 iframe 就被 cards 顶掉了（读到 None 是正常的，
    调用方要按「读不到」处理，不要当成「已完成」）。
    """
    return next((f for f in page.frames if "mycourse/studentcourse" in f.url), None)


CHAPTERS_JS = r"""() => [...document.querySelectorAll('.chapter_item[onclick*=toOld]')].map(e => {
    const own = selector => [...e.querySelectorAll(selector)]
        .filter(marker => marker.closest('.chapter_item') === e);
    const counters = own('input.jobUnfinishCount, .roundpoint.jobCount, .catalog_points_yi');
    const counts = counters.map(marker => {
        const raw = (marker.tagName === 'INPUT' ? marker.value : marker.textContent).trim();
        return /^\d+$/.test(raw) ? Number(raw) : null;
    });
    const positive = counts.some(count => count > 0);
    // ⚠️ 「已完成」只认 `icon_yiwanc`（绿勾 + 悬停「已完成」）。**不能**把
    // `catalog_points_yi == 0` 当成完成 —— 那是**黄点**（未完成）的样子。
    //
    // 2026-12-11 实测「国家安全教育（2026秋季）」：可点开 47 节里，
    //   18 节 `icon_yiwanc`（已完成）
    //   26 节 黄点 catalog_points_yi=0 但**未完成**
    //    3 节 有真实待完成任务点数（1/4/1）
    // 旧逻辑「计数器含 0 就算完成」把中间那 26 节全判成 done 直接跳过，
    // 用户看到的就是「全是黄点没完成，手动点一下就完成了」。
    //
    // 黄点节点开再退出就会变绿（平台按「访问过」记），所以这 26 节要靠
    // 真去点开一次来完成，不能跳过。
    const done = own('.icon_yiwanc').length > 0;
    const unreadable = counts.some(count => count === null);
    let status = 'unknown';
    if (positive) {
        status = 'pending';
    } else if (done) {
        status = 'done';
    } else if (!unreadable && counts.length > 0) {
        // 有计数器、读得出、全是 0，但没挂 icon_yiwanc = 黄点 = 还没完成
        status = 'yellow';
    }
    const onclick = e.getAttribute('onclick');
    const route = onclick.match(/\btoOld\(\s*['"]?(\d+)['"]?\s*,\s*['"]?(\d+)['"]?\s*,\s*['"]?(\d+)['"]?\s*,/);
    const totals = own('input.knowledgeJobCount').map(marker =>
        /^\d+$/.test(marker.value.trim()) ? Number(marker.value) : null);
    return {
        txt: (e.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40),
        onclick,
        course_id: route?.[1], chapter_id: route?.[2], clazz_id: route?.[3],
        catalog_counts: counts, catalog_totals: totals,
        catalog_done: status === 'done',
        catalog_yellow: status === 'yellow',
        catalog_status: status,
    };
})"""


async def chapters(page: Page, timeout_s: float = 15) -> list[dict[str, Any]]:
    """读取可打开的小节，并区分目录已完成、待办和未知状态。

    单次大 evaluate，但**必须带超时**：目录正在重渲染/父页面正在导航时
    `frame.evaluate` 会一直挂着，而外层没有任务级看门狗，整门课就停在这一步
    （日志表现：只有「打开章节」，之后再无输出）。等不到就当读不到。
    """
    zj = await _wait_frame(page, "mycourse/studentcourse", timeout_s)
    if zj is None:
        return []
    await _wait_js(zj, "() => !!document.querySelector('.chapter_item[onclick*=toOld]')", 6)
    try:
        return await asyncio.wait_for(zj.evaluate(CHAPTERS_JS), 10) or []
    except Exception:  # noqa: BLE001  超时或 frame 已失效
        return []


async def open_chapter(page: Page, chapter: dict[str, Any], settle_ms: int = 0,
                       ready_timeout: float = 12.0,
                       cards_wait: float = 6.0) -> bool:
    """点目录里的某一节。父页面会被 toOld 导航到 studentstudy。

    只等「内容 iframe（cards）」挂上就返回，**不等任务点渲染出来**。

    为什么不再等 `.ans-attach-ct`（原来的 `attach_wait=2.5`）
    --------------------------------------------------------
    这里压根判不出「这一节有没有任务点」，两头都不讨好：

      * 实测 4.1 疯狂的数字货币、1.1 什么是电子商务：真实点击后 **+1 秒**
        就有 `attach=1`（video iframe）。再等 2.5 秒是纯浪费。
      * 慢节 3~6 秒才渲染，2.5 秒等不到 → 上层拿到空列表 → 判成「空内容」。
        上一轮就是这条把 4.1 / 1.1 误报成「空内容节」，据此得出的结论全错。

    「有/无/几个任务点」只有 `attach_frames()` 的轮询能判（它等 cards 页
    `readyState === 'complete'` 且 `mArg.attachments` 明确为空才收工）。
    两处各等一遍的结果，永远是「短的把有内容的节判成空」。

    定位方式：先按 onclick 原文精确匹配（最可靠，同一个节不会歧义）；
    匹配不到时退回按节标题文本找：目录重新渲染后 onclick 里的 enc/参数会变
    （同一节、不同字符串），只认 onclick 就会「点不开 XXX，跳过」，整节白丢。

    **扫题场景把两个等待调小**：扫题只关心「这一节有没有测验」，
    完全不关心视频/PDF 有没有就绪。调用方传 `ready_timeout=3, cards_wait=2`。
    """
    zj = catalog_frame(page)
    if zj is None:
        return False
    try:
        # 带超时：目录 frame 在父页面导航期间会把 evaluate 挂住，
        # 而「点不开这一节」只该让这一节失败，不该拖死整门课。
        ok = await asyncio.wait_for(zj.evaluate(OPEN_CHAPTER_JS,
                                                {"oc": chapter.get("onclick") or "",
                                                 "txt": chapter.get("txt") or ""}), 10)
    except Exception:  # noqa: BLE001
        return False
    if not ok:
        return False
    if settle_ms:
        await page.wait_for_timeout(settle_ms)
        return True
    # 等到「知识卡/视频 iframe」出现，或者顶部任务点横幅出现
    left = max(0.0, float(ready_timeout))
    while left > 0:
        has_frame = any("knowledge/cards" in f.url or "ananas/modules/video" in f.url
                        for f in page.frames)
        if has_frame:
            break
        await asyncio.sleep(0.2)
        left -= 0.2
    # 任务点列表（.ans-attach-ct）比 iframe 慢；**这里不等**，交给
    # `attach_frames(wait_s=…)` 轮询。两处各等一遍的结果，是短的那个
    # 把有内容的节判成空内容（2026-12-10 实测 4.1/1.1 被误报为空）。
    return True


OPEN_CHAPTER_JS = """(arg) => {
    const items = [...document.querySelectorAll('.chapter_item')];
    let e = items.find(x => x.getAttribute('onclick') === arg.oc);
    if (!e && arg.txt) {
        // 退路：按可见文本匹配（目录重渲染后 onclick 变了）
        const want = arg.txt.trim();
        e = items.find(x => ((x.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 40) === want));
    }
    if (!e) return false;
    e.click();
    return true;
}"""


CARDS_MARK_JS = """() => {
  const at = [...document.querySelectorAll('.ans-attach-ct')].map(e => ({
      // `ans-job-finished` 是前端按 isPassed 立刻渲染的，0.6 秒就恒真，
      // 不代表任务点真完成（目录页仍会写「N 个待完成任务点」）。
      // 只把它当"视频进度够了"，真正完成与否交给目录页判定。
      fin: (e.className || '').includes('ans-job-finished'),
      video: !!e.querySelector('iframe[src*="ananas/modules/video"]'),
      work: !!e.querySelector('iframe[src*="work"]')
  }));
  const vids = at.filter(x => x.video);
  const tip = [...document.querySelectorAll('.jobLimitTip,.videoLimitTip')]
      .filter(e => { const s = getComputedStyle(e); return s.display !== 'none' &&
                     s.visibility !== 'hidden' && e.offsetParent !== null; })
      .map(e => (e.innerText || '').trim()).join(' | ');
  return {total: at.length,
          finished: at.filter(x => x.fin).length,
          videos: vids.length,
          video_done: vids.length > 0 && vids.every(x => x.fin),
          has_work: at.some(x => x.work),
          limit_tip: tip};
}"""

ATTACHES_JS = """() => [...document.querySelectorAll('.ans-attach-ct')].map(e => {
  const ifr = [...e.querySelectorAll('iframe')].map(f => f.src || '');
  const a = (e.querySelector('a[href]') || {}).href || '';
  const all = ifr.join(' ') + ' ' + a;
  const m = all.match(/ananas\\/modules\\/([a-z0-9_]+)/i);
  const module = (m ? m[1] : (all.includes('work') ? 'work'
                : all.includes('exam') ? 'exam' : 'other')).toLowerCase();
  const kind = module === 'video' ? 'video'
             : (module === 'work' || module === 'exam') ? 'quiz'
             : 'other';
  const title = (e.querySelector('.ans-attach-title,.attach-title,h3,h4') || {}).innerText
      || (e.getAttribute('title') || '');
  return {kind, module, fin: (e.className || '').includes('ans-job-finished'),
          title: (title || '').replace(/\\s+/g, ' ').trim().slice(0, 40),
          src: (ifr[0] || a || '').slice(0, 160)};
})"""


async def attaches(page: Page) -> list[dict[str, Any]]:
    """这一节里都有什么任务点（视频 / 测验作业 / 其它），以及做没做完。"""
    cards = next((f for f in page.frames if "knowledge/cards" in f.url), None)
    if cards is None:
        return []
    try:
        return await cards.evaluate(ATTACHES_JS)
    except Exception:  # noqa: BLE001
        return []


ATTACH_MODULES = ("video", "pdf", "live", "work", "exam", "document", "audio")


def module_of(src: str) -> str:
    """从 iframe src 判任务点类型。

    2026-12-09 实测「国家安全教育」全课任务点，有三类以前会被判错：

      * `ananas/modules/zt/hyperlink/index-pc.html` —— **外链任务点**。
        点一下 iframe 里的链接，平台 2 秒内就把 `ans-job-finished` 挂上
        （实测 9.3.3：点击前 fin=False，+2s fin=True）。
        以前它落到 `other`，被 `_pending_media` 直接排除，于是「一节只剩
        链接」的课永远刷不完。
      * `ananas/modules/zt/topicAttachment/index-pc.html` —— 知识图谱。
        没有可点的东西，属于真做不了（保留在 `other`）。
      * `ananas/modules/pdf/index.html` —— PDF/PPT。要滚到底才算完成。
    """
    low = (src or "").lower()
    if "zt/hyperlink" in low:
        return "link"
    if "zt/" in low:
        # topicAttachment（知识图谱）、vote（投票）这类：脚本做不了
        return "other"
    module = next((m for m in ATTACH_MODULES if f"modules/{m}" in low), None)
    if module is not None:
        return module
    if "work" in low:
        return "work"
    if "exam" in low:
        return "exam"
    return "other"


async def cards_alive(page: Page) -> bool:
    """内容页（cards frame）还在不在 —— 判的是**页面是否被平台卸载**。

    ⚠️ 以前这里判的是 `.ans-attach-ct` 的数量 > 0，那是错的：
    **本来就没有任务点的节**（阅读型、黄点型）会永远返回 False，于是上层
    把它当成「平台判后台、内容被清空」，重开一遍再重开一遍。

    实测 2026-12-11「国家安全教育（2026秋季）」：26 个黄点节每节都打出
    三条黄字 —— `attach_missing` / `cards_wiped` / `chapter_retry` —— 而
    实际点开一次就已经完成了。用户看到的就是「一大堆黄色错误日志，
    实际是完成了的」。

    现在判据是「cards frame 是否存在且文档已加载」：
      * frame 在、`readyState` 不是 loading → 页面活着（有没有任务点是另一回事）
      * frame 没了 / 文档为空 / 连 documentElement 都没有 → 真被卸载了
    """
    cards = next((f for f in page.frames if "knowledge/cards" in f.url), None)
    if cards is None:
        return False
    try:
        # 带超时：frame 正在导航时 evaluate 会挂住
        return bool(await asyncio.wait_for(cards.evaluate(
            "() => !!(document && document.documentElement"
            " && document.readyState !== 'loading')"), 5))
    except Exception:  # noqa: BLE001  frame 失效/超时 = 真没了
        return False


async def attach_frame_at(page: Page, idx: int) -> Any:
    """重新取「第 idx 个任务点」当前的 Frame。

    attach 里的 iframe 会被平台重载（换 src / 重建元素），之前拿到的 Frame
    就会失效。按 idx 重新解析，才能继续驱动同一个任务点，而不是放弃整节。

    ⚠️ **每一个 await 都必须带超时**。Playwright 的 locator 操作默认无限等待：
    `el.count()` / `el.element_handle()` / `h.content_frame()` 在 cards frame
    正在导航或已失效时会**永久挂住**。实测 2026-12-10：任务停在 `tail_seek`
    之后 15 分钟没有任何日志，就是死在这三个 await 上（补尾需要重新解析
    frame，而 frame 已经失效）。整个任务因此被卡死，另一个任务也跟着排不上。
    """
    cards = next((f for f in page.frames if "knowledge/cards" in f.url), None)
    if cards is None:
        return None
    try:
        el = cards.locator(".ans-attach-ct").nth(idx).locator("iframe").first
        if await asyncio.wait_for(el.count(), timeout=8) == 0:
            return None
        h = await asyncio.wait_for(el.element_handle(), timeout=8)
        if h is None:
            return None
        return await asyncio.wait_for(h.content_frame(), timeout=8)
    except Exception:  # noqa: BLE001  超时、frame 失效、页面关闭都当拿不到
        return None


async def attach_fin(page: Page, idx: int) -> bool:
    """第 idx 个任务点做完了吗。

    视频判据优先级：

    1. **服务端 `mArg.attachments[idx].isPassed`** —— 权威结论。`preload="none"`
       的视频没被 load 过时 `video.duration` 是 0，DOM 判据会把「已经刷完」
       误判成「没播」，于是 watch() 重新播一遍，反而撞播放器弹窗失败。
    2. 读不到 mArg 时才退回 DOM：走到末尾（`ended`，或距末尾 1 秒内）。
       以前这里是 `currentTime / duration >= 0.9`，但服务端的通过线是
       `playTime >= attDuration`（实测 ratio 0.9769 仍 isPassed:false），
       0.9 会让「播到 93%」被判成看完，然后被服务端否掉、重播、再否掉。
    3. `ans-job-finished` 只用来判非视频任务点；视频不能只看它 —— 那是前端按
       isPassed 立刻渲染的，页面加载 0.6 秒就恒真。
    """
    cards = next((f for f in page.frames if "knowledge/cards" in f.url), None)
    if cards is None:
        return False
    try:
        el = cards.locator(".ans-attach-ct").nth(idx)
        cls = await el.get_attribute("class") or ""
        if "ans-job-finished" not in cls:
            return False
        ifr = el.locator("iframe")
        if not await ifr.count():
            return True           # 非视频任务点（pdf/work/other）按 class 判
        src = (await ifr.first.get_attribute("src") or "").lower()
        if "modules/video" not in src:
            return True
        try:
            srv = await asyncio.wait_for(cards.evaluate(CARDS_PASSED_JS, idx), 8)
        except Exception:  # noqa: BLE001
            srv = None
        if srv is not None:
            return bool(srv.get("isPassed"))
        h = await ifr.first.element_handle()
        frame = await h.content_frame() if h is not None else None
        if frame is None:
            return False
        prog = await asyncio.wait_for(frame.evaluate(VID_PROGRESS_JS), 8)
        return bool(prog and prog.get("passed"))
    except Exception:  # noqa: BLE001
        return False


VID_PROGRESS_JS = """() => {
  const v = document.querySelector('video');
  if (!v) return null;
  const d = (isFinite(v.duration) && v.duration > 0) ? v.duration : 0;
  const t = v.currentTime || 0;
  // 通过线必须和服务端一致。服务端按 `playTime >= attDuration` 判 isPassed
  // （实测 ratio 0.9769 / 0.9649 仍然 isPassed:false），所以这里不能再用
  // `t >= d*0.9`：那会让「播到 93%」被判成看完，接着被服务端否掉、重播、
  // 再否掉 —— 一节视频无限重开，任务永远 failed。只有真的走到末尾
  // （ended，或距末尾 1 秒以内）才算通过。
  return {t: t, dur: d, ended: !!v.ended,
          passed: d > 0 && (!!v.ended || t >= d - 1)};
}"""


# 服务端视角的权威进度。和 VID_PROGRESS_JS 的区别：
#
# * `preload="none"` 的视频，播放器没真正 load 过时 `video.duration` 是 NaN/0，
#   于是 `passed` 恒为 false —— 哪怕服务端已经记了 `isPassed:true`。
#   实测 6.1「安全还是不安全」：DOM 报 `{t:419, dur:0, passed:false}`，
#   而 mArg 报 `{isPassed:true, playTime:419000, attDuration:472}`。
#   这时候再去 play() 就是「视频已刷完却重新刷」，会撞上播放器弹窗然后失败。
# * `mArg.attachments[i]` 只覆盖**当前分页**（num=0 是视频，num=1 是章节测验），
#   索引与 DOM 的 `.ans-attach-ct` 逐个对齐，所以按 idx 取即可。
#
# 返回 `None` 表示「读不到」（mArg 不在这个 frame 上、索引越界、结构变了），
# 调用方必须退回到 DOM 判据，不能把「读不到」当成「没完成」或「已完成」。
CARDS_PASSED_JS = """(idx) => {
  const a = (window.mArg && window.mArg.attachments) || [];
  if (!a.length || idx < 0 || idx >= a.length) return null;
  const x = a[idx] || {};
  // 注意单位：playTime 是**毫秒**，attDuration 是**秒**。
  // 直接相除会得到 887.7 这种数（419000/472），判断比例前必须先换算。
  const d = Number(x.attDuration) || 0;
  const p = (Number(x.playTime) || 0) / 1000;
  // isPassed 是服务端给的结论；playTime/attDuration 是它的依据，两个都带出去便于打日志
  return {isPassed: x.isPassed === true, playTime: p, attDuration: d,
          ratio: d > 0 ? p / d : 0, type: x.type || '', jobid: x.jobid || ''};
}"""


async def attach_frames(page: Page, wait_s: float = 12.0,
                        interval: float = 0.25) -> list[dict[str, Any]]:
    """把这一节的任务点逐个拆开：每个 attach 是什么、做完没有、对应的 iframe Frame。

    为什么必须按 attach 拆
    ----------------------
    一个节里可以挂 2~4 个视频任务点，它们的 iframe src **完全相同**
    （`/ananas/modules/video/index.html?v=2026-1113-2201`，没有 id）。按 URL 找
    `page.frames` 里的第一个，永远只会拿到第 1 个视频 —— 实测 6.2 商业银行的业务
    有 4 个视频，我们只播了第 1 个，其余 3 个 `currentTime` 一直是 0。
    只有用 attach 元素里那个 iframe 的 ElementHandle 去 `content_frame()`，
    才能拿到「这一个」任务点的 frame。

    为什么要等（`wait_s`）
    ----------------------
    cards frame 挂上 ≠ `.ans-attach-ct` 已经渲染：平台先建好 iframe，再异步拉
    mdata 才把任务点列表画出来。原来这里只 `count()` 一次，拿到 0 就直接返回空，
    上层打一句「读不到任务点」然后 `continue` —— 而 `continue` 会烧掉一轮
    `chapter_retry`，实测 13 次里 10 次是这种假失败，每次还白等 19 秒（重开这一节
    的固定开销）。现在改成轮询等待，并且用两条判据决定「真的没有」：

      * cards 页 `readyState === 'complete'`（文档已画完），且
      * `window.mArg.attachments` 明确是空数组（服务端就说这节没有任务点）

    两个条件连续两次都成立才提前收工 —— 纯阅读/讨论型小节不用白等 8 秒。
    """
    cards = next((f for f in page.frames if "knowledge/cards" in f.url), None)
    if cards is None:
        return []
    ct = cards.locator(".ans-attach-ct")
    n, waited = await _attach_count(cards, ct, wait_s, interval)
    if n <= 0:
        return []
    out: list[dict[str, Any]] = []
    for i in range(n):
        el = ct.nth(i)
        try:
            cls = await el.get_attribute("class") or ""
            ifr = el.locator("iframe")
            k = await ifr.count()
            src = (await ifr.first.get_attribute("src") or "") if k else ""
            module = module_of(src)
            frame = None
            if k:
                h = await ifr.first.element_handle()
                if h is not None:
                    frame = await h.content_frame()

            # `ans-job-finished` 不能单独用来判「做完」。学习通 2026 版在 cards
            # 加载后 0.6 秒就按 isPassed（观看时长够了）给每个 attach 挂上这个
            # class —— 一节都没播的课，38 节视频全是 fin=True，于是 _pending_media
            # 认为没活干，整门课一节不播就"刷完"。视频必须自己报进度。
            cards_fin = "ans-job-finished" in cls
            fin = cards_fin
            prog = None
            srv = None
            if module == "video":
                # 先问服务端：isPassed 是权威结论，preload=none 下 DOM 的
                # duration 是 0，只看 DOM 会把「已刷完」误判成「没播」，
                # 于是重新 play → 撞播放器弹窗 → 失败。
                try:
                    srv = await asyncio.wait_for(cards.evaluate(CARDS_PASSED_JS, i), 8)
                except Exception:  # noqa: BLE001  cards 可能正在重载
                    srv = None
                if srv is not None:
                    fin = bool(srv.get("isPassed"))
                elif frame is not None:
                    try:
                        prog = await asyncio.wait_for(frame.evaluate(VID_PROGRESS_JS), 8)
                    except Exception:  # noqa: BLE001
                        prog = None
                    # 拿不到时长（preload=none 时 dur 是 NaN）就当没播过
                    fin = bool(prog and prog.get("passed"))
            out.append({"idx": i, "module": module,
                        "fin": fin, "cards_fin": cards_fin,
                        "server": srv, "progress": prog,
                        "frame": frame, "src": src, "waited": waited})
        except Exception:  # noqa: BLE001
            continue
    return out


async def _attach_count(cards, ct, wait_s: float, interval: float) -> tuple[int, float]:
    """等 `.ans-attach-ct` 出现，返回 (数量, 实际等了几秒)。

    只要拿到 >0 就立刻返回；否则一直等到预算用完。

    ⚠️ 不要用 `mArg.attachments` 为空来提前收工。实测（7.5 / 7.7）刚打开一节时
    `document.readyState` 已经是 `complete`、`window.mArg.attachments` 也还是空
    数组，**而 DOM 里其实马上就会有 `.ans-attach-ct`**。提前收工会把「还没画出来」
    误判成「这节没有任务点」，日志写「没有可读的任务点（任务点 0/1）」自相矛盾，
    还白烧一整轮 `chapter_retry`（每轮都要重开这一节，约 19 秒）。
    真·空节（纯阅读/讨论）多等十几秒只发生一次，比误判便宜得多。
    """
    step = max(0.05, float(interval or 0.25))
    budget = max(0.0, float(wait_s or 0.0))
    waited = 0.0
    while True:
        try:
            n = await ct.count()
        except Exception:  # noqa: BLE001  frame 正在导航
            n = 0
        if n > 0:
            return n, waited
        if waited >= budget:
            return n, waited
        await asyncio.sleep(step)
        waited += step


async def attach_passed(page: Page, idx: int) -> dict[str, Any] | None:
    """单独问一次「第 idx 个视频任务点，服务端现在认不认通过」。

    播完一个视频之后要立刻回问一次：服务端的 `playTime` 是播放器定时上报的，
    最后一小段要过几秒才落账。不回问就只能以为「播完 = 通过」，然后被目录
    打回来重播 —— 那正是 46 节卡死的循环。
    """
    cards = next((f for f in page.frames if "knowledge/cards" in f.url), None)
    if cards is None:
        return None
    try:
        return await asyncio.wait_for(cards.evaluate(CARDS_PASSED_JS, idx), 8)
    except Exception:  # noqa: BLE001  cards 可能正在重载
        return None


async def marks(page: Page) -> dict[str, Any]:
    """当前节的完成情况。

    判据在 `knowledge/cards` 里：每个任务点是一个 `div.ans-attach-ct`，
    完成后会加上 `ans-job-finished`。比页面顶部弹窗（那玩意儿只在「没完成」时才显示）
    可靠得多，而且 cards 一加载就能读到，不用等。
    """
    cards = next((f for f in page.frames if "knowledge/cards" in f.url), None)
    if cards is None:
        return {"task_text": "", "done": False, "video_done": False, "has_video": False,
                "limit_tip": "", "total": 0, "finished": 0}
    try:
        info = await asyncio.wait_for(cards.evaluate(CARDS_MARK_JS), 10)
    except Exception:  # noqa: BLE001
        info = {}
    vd = bool(info.get("video_done"))
    return {
        "task_text": f"任务点 {info.get('finished', 0)}/{info.get('total', 0)}"
                     + ("（已全部完成）" if info.get("total") and
                        info.get("finished") == info.get("total") else ""),
        "done": bool(info.get("total")) and info.get("finished") == info.get("total"),
        "video_done": vd,
        "has_video": bool(info.get("videos")),
        "limit_tip": info.get("limit_tip") or "",
        "total": info.get("total", 0),
        "finished": info.get("finished", 0),
    }

CHAPTER_STATE_JS = r"""(kid) => {
  const items = [...document.querySelectorAll('.chapter_item[onclick*=toOld]')];
  const e = items.find(x => (x.getAttribute('onclick') || '').includes("'" + kid + "'")
                         || (x.getAttribute('onclick') || '').includes('"' + kid + '"'));
  if (!e) return null;
  const own = sel => [...e.querySelectorAll(sel)].filter(m => m.closest('.chapter_item') === e);
  const yi = own('.catalog_points_yi').map(m => (m.textContent || '').trim());
  const totals = own('input.knowledgeJobCount').map(m => (m.value || '').trim());
  const done = e.matches('.icon_yiwanc') || own('.icon_yiwanc').length > 0;
  const pend = yi.reduce((a, v) => a + (/^\d+$/.test(v) ? Number(v) : 0), 0);
  return {pending: pend, totals: totals.map(v => /^\d+$/.test(v) ? Number(v) : null),
          catalog_done: done, has_counters: yi.length > 0};
}"""


async def chapter_state(page: Page, chapter_id: str) -> dict[str, Any] | None:
    """从**目录页**读某一节的权威完成状态。

    这是唯一可信的来源：目录由服务端渲染，`catalog_points_yi` 表示还剩几个
    任务点没完成；`icon_yiwanc` 表示整节结束。

    不能用 `cards` 里的 `ans-job-finished`：那是前端按 `isPassed`（观看时长
    达标）立刻渲染的，页面加载 0.6 秒就恒真，与"任务点是否完成"无关 ——
    实测一节都没播的课上，38 节全部挂着这个 class。
    """
    zj = catalog_frame(page)
    if zj is None:
        return None
    try:
        return await asyncio.wait_for(zj.evaluate(CHAPTER_STATE_JS, chapter_id), 10)
    except Exception:  # noqa: BLE001  目录可能正在重渲染
        return None


# ---------------------------------------------------------------- 章节分页
#
# 学习通 2026 版的一节可以有**多个任务点，分页摆放**：`studentstudy` 顶层有
#   <li id="dct1" onclick="changeDisplayContent(1,2,'<kid>','<cid>','<clazz>','')">1视频</li>
#   <li id="dct2" onclick="changeDisplayContent(2,2,'<kid>','<cid>','<clazz>','')">2章节测验</li>
# 点第 2 个标签才会让 cards 换成 `num=1` 那一页（里面是 workid 任务点），
# 并新挂载 `ananas/modules/work/index.html` 与
# `mooc-ans/work/doHomeWorkNew?workAnswerId=..&workId=..&api=1&..`。
#
# 不点它的话，`.ans-attach-ct` 里**只有视频**：视频看完 cards 就挂
# `ans-job-finished`，脚本以为整节完成，而目录里 `catalog_points_yi` 一直是 1
# —— 这就是「40 节一节没播也全跳过 / 播完了还是未完成」的真因。

CHAPTER_TABS_JS = """() => {
  const ul = document.querySelector('.prev_ul');
  if (!ul) return [];
  return [...ul.querySelectorAll('li')].map((li, i) => ({
    index: i + 1,
    id: li.id || '',
    text: (li.innerText || '').replace(/\\s+/g, ' ').trim(),
    active: (li.className || '').includes('active'),
    onclick: (li.getAttribute('onclick') || '').slice(0, 160),
  }));
}"""


async def chapter_tabs(page: Page) -> list[dict[str, Any]]:
    """这一节顶层的分页标签（1视频 / 2章节测验 / 3讨论 …）。

    返回空列表表示没有分页 —— 老版本课程或者整节只有一个任务点。
    """
    try:
        return await asyncio.wait_for(page.evaluate(CHAPTER_TABS_JS), 8) or []
    except Exception:  # noqa: BLE001
        return []


async def switch_tab(page: Page, index: int, settle_ms: int = 1200) -> bool:
    """切到第 index 个分页标签（1 基）。已经激活就只等页面稳定。"""
    tabs = await chapter_tabs(page)
    if not tabs or index < 1 or index > len(tabs):
        return False
    tab = tabs[index - 1]
    if tab.get("active"):
        await page.wait_for_timeout(settle_ms)
        return True
    sel = f"#{tab['id']}" if tab.get("id") else f".prev_ul > li:nth-child({index})"
    try:
        await page.click(sel, timeout=8000)
    except Exception:  # noqa: BLE001  标签可能被遮住，退回 JS 点击
        try:
            await page.evaluate("""(i) => {
              const li = document.querySelectorAll('.prev_ul > li')[i - 1];
              if (li) li.click();
            }""", index)
        except Exception:  # noqa: BLE001
            return False
    await page.wait_for_timeout(settle_ms)
    return True


# 这些分页里的任务点由 `_chapter_test` / 讨论流程处理，不该被当成「媒体任务点」
NON_MEDIA_TAB_HINTS = ("测验", "作业", "考试", "讨论")


async def _click_quiz_attach(page: Page, att: dict[str, Any]) -> bool:
    """点开 cards 里第 `att["idx"]` 个测验任务点的 iframe。

    有的课件不需要「切分页」，直接点 attachment 里的 iframe 就能展开答题页
    （实测「国家安全教育」9.5：`ananas/modules/work/index.html` →
    `/mooc-ans/api/work?api=1&workId=…`）。
    """
    cards = next((f for f in page.frames if "knowledge/cards" in f.url), None)
    if cards is None:
        return False
    try:
        el = cards.locator(".ans-attach-ct").nth(int(att.get("idx") or 0))
        ifr = el.locator("iframe").first
        if not await ifr.count():
            return False
        handle = await ifr.element_handle()
        if handle is not None:
            frame = await handle.content_frame()
            if frame is not None:
                # 已经挂上了，直接算成功；下面的等待会读它的 URL
                return True
        try:
            await ifr.click(timeout=8000)
        except Exception:  # noqa: BLE001  遮住时退回 JS 点击
            await ifr.evaluate("e => e.click()")
        return True
    except Exception:  # noqa: BLE001
        return False


# 答题/成绩页 frame 的 URL 特征。学习通有两套：
#   * 老：`mooc-ans/work/doHomeWorkNew?...`
#   * 新：`mooc-ans/api/work?api=1&workId=…`（实测「国家安全教育」整节测验）
QUIZ_FRAME_HINTS = ("dohomeworknew", "dowork", "selectworkquestion", "/api/work")


def _is_quiz_frame(url: str) -> bool:
    u = (url or "").lower()
    return any(h in u for h in QUIZ_FRAME_HINTS)


async def has_quiz_attach(page: Page, wait_s: float = 6.0) -> bool:
    """这一节里有没有**测验类任务点**（`module` 为 work/exam 的 attach）。

    为什么不能只看分页名：`chapter_tabs()` 给的分页文本五花八门 ——
    实测「国家安全教育」第 9.5 节整节就是一个章节测验，只有**一个分页，
    名字叫 `1`**，但 cards 里明明挂着 `module=work` 的任务点
    （`title: 第八章 单元测验`）。只看「分页名里有没有『测验』」会把它判成
    「这节没有测验」，扫题/交卷整条路都不走 —— 实测 47 节全被判成无测验。

    所以判据要两部分取并集：**分页名** 或 **任务点类型**。

    ⚠️ **必须轮询等渲染**（2026-12-11 实测）。`open_chapter()` 现在只等 cards
    frame 挂上就返回（不再等 `.ans-attach-ct`，见那边的注释），而任务点是之后
    才异步画出来的。只读一次会拿到空列表：

        1.3 货币形态的演变及货币的计量
            open_chapter 返回后**立刻**判 → quiz=False, attach=0
            +2 秒再判              → quiz=True,  attach=2   ← 真值

        7.3 中央银行的性质与职能
            立刻判 → quiz=False，虽然 attach=3 但 iframe src 还没填，kind 全判成 other

    这就是「扫题不会识别藏在章节里的测验」的真因：不是识别逻辑错，是**读早了**。
    扫题那边为了快把 `ready_timeout` 压到 3 秒，但那只影响 open_chapter，
    这里的轮询才是决定性的。

    `wait_s` 上限：实测任务点 1~2 秒出来，6 秒足够；纯阅读型节会等满（这也是
    它们本来就慢的原因）。扫题可以调小，但**不要低于 3**。
    """
    try:
        tabs = await chapter_tabs(page)
        if any(any(h in (t.get("text") or "") for h in ("测验", "作业", "考试"))
               for t in tabs):
            return True
    except Exception:  # noqa: BLE001
        pass

    # 轮询：任务点列表是异步画的，且 iframe 的 src 要再晚一点才填上。
    # 只读一次会把「刚点开」误判成「没有测验」。
    deadline = asyncio.get_event_loop().time() + max(0.0, float(wait_s))
    while True:
        atts = await attaches(page)
        if any(x.get("kind") == "quiz" for x in atts):
            return True
        # 全部 attach 都已经拿到 src（不再是空串）时，说明渲染完成 —— 没 quiz
        # 就是真没有，不用等满。
        if atts and all(x.get("src") for x in atts):
            return False
        if asyncio.get_event_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.3)


async def click_hyperlink(att: dict[str, Any]) -> dict[str, Any]:
    """点开「外链」任务点：这是它唯一的完成方式。

    实测（9.3.3，2026-12-09）：`zt/hyperlink` iframe 里就是一个
    `a[href]`（`【百度百科】数字经济`，target=_blank）加一个「打开链接」按钮。
    **点一下，平台 2 秒内就挂上 `ans-job-finished`** —— 不需要真的等页面加载完，
    也不需要把新窗口留在那儿。所以这里 `no_wait_after=True` 点完就返回，
    由上层等 `fin` 出现。
    """
    frame = att.get("frame")
    if frame is None:
        return {"ok": False, "err": "没有 frame"}
    # 优先点真正的链接；没有链接再点「打开链接」按钮
    for sel in ("a[href]", ".previewUrlPath", "a"):
        try:
            el = frame.locator(sel).first
            if await el.count() == 0:
                continue
            try:
                await el.click(timeout=6000, no_wait_after=True)
            except Exception:  # noqa: BLE001  被遮住/不可见时退回 JS 点击
                await frame.evaluate(
                    """(s) => { const a = document.querySelector(s); if (a) a.click(); }""",
                    sel)
            return {"ok": True, "sel": sel}
        except Exception:  # noqa: BLE001
            continue
    # 最后一招：整页里任何 a
    try:
        clicked = await frame.evaluate("""() => {
          const a = document.querySelector('a[href]');
          if (!a) return false;
          a.click();
          return true;
        }""")
        return {"ok": bool(clicked), "sel": "js-any-a"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "err": str(exc)[:120]}


async def _ct_count(page: Page) -> int:
    """当前这一页 cards 里 `.ans-attach-ct` 的数量（读不到算 0）。"""
    cards = next((f for f in page.frames if "knowledge/cards" in f.url), None)
    if cards is None:
        return 0
    try:
        return await asyncio.wait_for(cards.locator(".ans-attach-ct").count(), 5)
    except Exception:  # noqa: BLE001  cards 正在重载
        return 0


async def _ct_count_wait(page: Page, timeout_s: float = 5.0) -> int:
    """切页之后任务点是异步画的，给几秒轮询；见到 >0 立刻返回。"""
    waited = 0.0
    while True:
        n = await _ct_count(page)
        if n > 0 or waited >= timeout_s:
            return n
        await asyncio.sleep(0.3)
        waited += 0.3


async def ensure_attach_tab(page: Page, settle_ms: int = 900) -> dict[str, Any]:
    """切到「真的有任务点」的那一页，返回 `{tab, count, switched, text, tabs}`。

    为什么需要它
    ------------
    超星的一节可以分页摆放：`1学习目标 / 2视频 / 3章节测验`。打开章节时默认
    激活的是**第 1 页（学习目标）**，那一页的 `knowledge/cards` 里一个
    `.ans-attach-ct` 都没有 —— 任务点在「2视频」页里，要切过去平台才把
    `num=1` 的那份 cards 挂上。

    于是 `attach_frames()` 在默认页上永远读到 0 个任务点。更糟的是这种新课包
    （2026 版）目录页**不给** `catalog_points_yi` 计数器，上层看到
    「内容页 0 个 + 目录 0 个」就判「这节没有任务点、已跳过」——
    实测「创新思维训练」24 节**全部**这样被跳过，一节视频都没播。

    策略：当前页有任务点就直接用；否则按分页顺序逐个切过去探，优先跳过
    测验/作业页（那些由 `_chapter_test` 处理）。全都没有才返回 count=0。
    """
    n = await _ct_count(page)
    tabs = await chapter_tabs(page)
    if n > 0 or not tabs:
        return {"tab": None, "count": n, "switched": False, "tabs": len(tabs)}

    media = [t for t in tabs
             if not any(h in (t.get("text") or "") for h in NON_MEDIA_TAB_HINTS)]
    others = [t for t in tabs if t not in media]
    for tab in media + others:
        idx = int(tab.get("index") or 0)
        if idx <= 0 or tab.get("active"):
            continue
        if not await switch_tab(page, idx, settle_ms=settle_ms):
            continue
        n = await _ct_count_wait(page)
        if n > 0:
            return {"tab": idx, "count": n, "switched": True,
                    "text": tab.get("text") or "", "tabs": len(tabs)}
    return {"tab": None, "count": 0, "switched": False, "tabs": len(tabs)}


async def quiz_tab_count(page: Page) -> int:
    """这一节有几个「测验/作业/考试/讨论」分页。

    只为对账用：目录说这一节一共 N 个任务点，而 `media_tabs` 只统计媒体分页。
    差值若正好等于这里的数量，说明差的那些就在测验页上，不是「读不到任务点」。
    """
    tabs = await chapter_tabs(page)
    return sum(1 for t in tabs
               if any(h in (t.get("text") or "") for h in NON_MEDIA_TAB_HINTS))


def catalog_vs_attaches(cst: dict[str, Any] | None, attaches: int,
                        quizzes: int = 0) -> dict[str, Any]:
    """目录声明的任务点数 与 内容页实际看到的 对账。

    纯函数（无 IO），便于单测。

    * `expected`：目录里 `knowledgeJobCount` 之和（这一节**一共**几个任务点）
    * `found`：内容页 `media_tabs` 看到几个
    * `quizzes`：被跳过的测验分页数
    * `gap`：`expected - found - quizzes`，即「目录说有、两边都看不到」的数量。
      目录没有计数器时返回 `None` —— 那时无从对账，不能当成 0 去下结论。
    """
    totals = [t for t in ((cst or {}).get("totals") or []) if isinstance(t, int)]
    expected = sum(totals) if totals else None
    found = max(0, int(attaches))
    quiz = max(0, int(quizzes))
    gap = None if expected is None else max(0, expected - found - quiz)
    return {"expected": expected, "found": found, "quizzes": quiz, "gap": gap}


async def media_tabs(page: Page, settle_ms: int = 900) -> list[dict[str, Any]]:
    """列出**所有**分页里带任务点的那些页，返回 `[{tab, text, atts}]`。

    为什么必须遍历全部分页：超星把一节拆成 N 个分页，**每个分页各挂一个任务点**。
    实测「国家安全教育」8.2.2：3 个分页各挂 1 个视频，其中 2 个从未被播过。

    ⚠️ `atts[i]["idx"]` 是**分页内**的位置（`attach_frames` 用 `range(n)` 生成），
    不同分页各自从 0 开始。三页各 1 个 attach 时，三个 idx 全是 0 会互相覆盖
    （`stuck` 集合、`_fr(idx)` 重解析都会串）。所以这里给每个 attach 加一个
    **全局唯一的 `key`**，格式 `"<tab>#<idx>"`，后续凡是需要区分「哪一个
    任务点」的地方都用它。
    """
    tabs = await chapter_tabs(page)
    if not tabs:
        atts = await attach_frames(page, wait_s=4.0)
        for a in atts:
            a["key"] = f"0#{a['idx']}"
            a["tab"] = 0
        return [{"tab": None, "text": "", "atts": atts}] if atts else []
    out: list[dict[str, Any]] = []
    for tab in tabs:
        idx = int(tab.get("index") or 0)
        if idx <= 0:
            continue
        # 跳过明显的非媒体分页（测验/作业/讨论由其它流程处理）
        if any(h in (tab.get("text") or "") for h in ("测验", "作业", "考试", "讨论")):
            continue
        try:
            if not await switch_tab(page, idx, settle_ms=settle_ms):
                continue
        except Exception:  # noqa: BLE001
            continue
        atts = await attach_frames(page, wait_s=4.0)
        for a in atts:
            a["key"] = f"{idx}#{a['idx']}"
            a["tab"] = idx
        if atts:
            out.append({"tab": idx, "text": tab.get("text") or "", "atts": atts})
    return out


async def open_chapter_test(page: Page, node: dict[str, Any] | None = None,
                            timeout_ms: int = 12_000) -> Any:
    """切到「章节测验」那一页，返回答题页 frame（`doHomeWorkNew`）。

    已经是成绩页时返回成绩页 frame；这一节没有测验分页则返回 None。

    传了 `node` 时，如果当前页已经没有分页（典型原因是调用方刚用
    `open_course(force=True)` 回目录页读了权威状态，章节页被导航走了），
    会先把这一节重新打开再找分页 —— 否则 `chapter_tabs` 返回空列表，
    调用方只会看到一句「切过去没等到答题页」，把真因盖掉。

    `timeout_ms` 从 30 秒收到 12 秒：实测答题页正常 1.5~4 秒就出来，等不满
    30 秒的只有两种 —— 这一节根本没有测验（`chapter_tabs` 已经说过没有），
    或平台把 work iframe 拦了。前者在切页之前就返回了，后者多等 18 秒也不会
    变好，只是让一节白耗半分钟。
    """
    tabs = await chapter_tabs(page)
    if not tabs and node:
        await open_chapter(page, node)
        await asyncio.sleep(3)
        tabs = await chapter_tabs(page)
    target = None
    for tab in tabs:
        if "测验" in (tab.get("text") or "") or "作业" in (tab.get("text") or ""):
            target = tab
            break
    if target is not None:
        await switch_tab(page, int(target["index"]))
    else:
        # 没有「章节测验」分页，但这一节可能就是**整节一个测验**（分页名只叫
        # `1`，cards 里挂着 module=work）。实测「国家安全教育」9.5 章节测试
        # 正是这种结构 —— 早先这里直接 return None，调用方只看到
        # 「切过去没等到答题页」，一节测验就此完全错过。
        #
        # 做法：先看 cards 里有没有 quiz 任务点；有就直接点它的 iframe。
        atts = await attaches(page)
        quiz_atts = [x for x in atts if x.get("kind") == "quiz"]
        if not quiz_atts:
            return None
        clicked = await _click_quiz_attach(page, quiz_atts[0])
        if not clicked:
            return None
    deadline = timeout_ms / 1000.0
    waited = 0.0
    while waited < deadline:
        for f in page.frames:
            try:
                u = f.url or ""
            except Exception:  # noqa: BLE001
                continue
            if _is_quiz_frame(u):
                return f
        await page.wait_for_timeout(500)
        waited += 0.5
    return None
