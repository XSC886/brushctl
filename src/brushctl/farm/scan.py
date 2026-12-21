"""扫描学习者账号下的课程（学习通先做），写进 `course` 表。

两层：
  shallow —— 只打课程列表页，拿到 courseId / clazzid / cpi / 课程名 / 入口 URL。
             一次 ~8 秒，登录后自动跑。
  deep    —— 逐门进课程页，读目录节数、左栏「作业/考试/讨论」角标数、任务点进度。
             一门 ~15 秒，所以按需触发（用户在界面上点某门课的「扫描」）。

界面新建任务时只从 `course` 表里选课，不再让人手填 URL。
"""
from __future__ import annotations

import asyncio
import re
import threading
import time
from typing import Any

from playwright.async_api import Page

from ..db import db, j, now, uj
from . import chaoxing
from .browser import BrowserSlot

SCAN_SLOT = 96          # 专供扫描用的槽位，profile 目录 data/profiles/slot96
_LOCK = threading.Lock()  # 同一时刻只跑一个扫描（共用一个 profile 目录）


# ------------------------------------------------------------------ 页面读取

async def shallow(page: Page) -> list[dict[str, Any]]:
    """课程列表页 → 课程数组。"""
    return await chaoxing.discover_courses(page)


NAV_JS = """() => {
  const out = [];
  const cands = [...document.querySelectorAll('a, li, div, span')]
      .filter(e => e.children.length <= 2);
  for (const e of cands) {
    const t = (e.innerText || '').replace(/\\s+/g, ' ').trim();
    if (!t || t.length > 24) continue;
    if (!/(作业|考试|讨论|任务点|章节)/.test(t)) continue;
    const m = t.match(/(\\d+)\\s*(\\/\\s*\\d+)?/);
    out.push({label: t, num: m ? parseInt(m[1], 10) : null,
              total: m && m[2] ? parseInt(m[2].replace(/\\D/g, ''), 10) : null});
  }
  return out;
}"""


async def _tab_frame(page: Page, tag: str, hint: str, wait_s: float = 8.0):
    """在已经打开的课程页里点左栏 tab（作业/考试/章节），返回它加载出来的 iframe。

    关键：不再重新导航进课程（原来每读一层都要 open_course 一次，白等十几秒）。
    """
    try:
        link = await page.query_selector(f"li[dataname='{tag}'] a")
        if link is None:
            link = await page.query_selector(f"text={hint}")
    except Exception:  # noqa: BLE001
        link = None
    if link is None:
        return None
    try:
        await link.click(timeout=6_000)
    except Exception:  # noqa: BLE001
        return None
    left = wait_s
    while left > 0:
        for f in page.frames:
            if hint in f.url:
                try:
                    ready = await f.evaluate("() => !!document.body")
                except Exception:  # noqa: BLE001
                    ready = False
                if ready:
                    return f
        await asyncio.sleep(0.25)
        left -= 0.25
    return None


def assessment(text: str, kind: str) -> dict[str, Any]:
    # 只认明确的完成数，不把日期、成绩、分页或任意分数当成完成率。
    empty = {'done': None, 'total': None, 'checked': now()}
    matches = set(re.findall(r'(?m)^[ \t]*(?:已完成|已提交|已交卷)[ \t]*(?:作业|考试)?[ \t]*[:：]?[ \t]*(\d+)[ \t]*/[ \t]*(\d+)[ \t]*$', text))
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    if '已完成' in lines and '未完成' in lines and not matches:
        # 列表的筛选标签与独立汇总行；不接受正文分数、日期和分页。
        ratios = [re.fullmatch(r'(\d+)\s*/\s*(\d+)', x) for x in lines]
        pairs = [m.groups() for m in ratios if m]
        if not pairs and any(re.fullmatch(r'(?:暂无|没有)(?:任何|相关|可用的)?' + kind + r'[。！!]?', x) for x in lines):
            return dict(empty, done=0, total=0)
        if len(pairs) == 1 and not re.search(r'下一页|共\s*\d+\s*页|成绩|得分', text):
            matches = set(pairs)
    # 未开放条目能确定存在，但无法由可见行数推断整页总数。
    if kind == '考试' and '全部' in lines and '已完成' in lines and '未完成' in lines:
        if any(line in ('未开始', '未开放') for line in lines[lines.index('未完成') + 1:]):
            empty['has_future'] = True
    if len(matches) == 1:
        done, total = map(int, matches.pop())
        if done <= total:
            if empty.get('has_future') and done == total:
                return empty
            return dict(empty, done=done, total=total)
    if re.fullmatch(r'(?:暂无|没有)(?:任何)?' + kind + r'[。！!]?', text.strip()):
        return dict(empty, done=0, total=0)
    if re.search(r'下一页|共\s*\d+\s*页', text):
        return empty
    states = {'已交卷','已提交','已批阅','已完成','待批阅','已交','已批改'}
    pending = {'未交','未交卷','未提交','未完成','进行中','待重交','缺考','未开始','未开放'}
    if '全部' in lines and '未完成' in lines and '已完成' in lines:
        lines = lines[max(lines.index('未完成'), lines.index('已完成')) + 1:]
    rows = [line for line in lines if line in states | pending]
    count = re.search(r'共\s*(\d+)\s*(?:个|份|项|场|条)', text)
    if count and rows and len(rows) == int(count[1]):
        return dict(empty, done=sum(s in states for s in rows), total=len(rows),
                    future=sum(s in ('未开始', '未开放') for s in rows))
    return empty


async def _list_info(frame, kind):
    result = assessment('', kind)
    if frame is None:
        return dict(result, failed=True)
    previous = None
    for _ in range(16):
        try:
            text = await frame.locator('body').inner_text(timeout=1000)
            result = assessment(text, kind)
            snapshot = await frame.evaluate("""() => {
                const visible = el => el.getClientRects().length > 0;
                const rows = [...document.querySelectorAll('.bottomList > ul > li')].filter(visible);
                const paged = [...document.querySelectorAll('.pagination,.pageDiv,.pageList,.loadMore,.pageNum')].some(el => visible(el) && (el.innerText.trim() || el.querySelector('a,button,input') || el.matches('.loadMore')));
                return {paged, states: rows.map(row => {
                    const labels = [...row.querySelectorAll('.status')].filter(visible);
                    return labels.length === 1 ? labels[0].innerText.trim() : '';
                })};
            }""")
            states = snapshot['states']
            if snapshot['paged'] or re.search(r'下一页|加载更多|共\s*\d+\s*页', text):
                return assessment('', kind)
            if states:
                declared = re.search(r'共\s*(\d+)\s*(?:个|份|项|场|条)', text)
                size = int(declared[1]) if declared else len(states)
                if size != len(states):
                    result = assessment('', kind)
                elif result['total'] is None and all(states) and not any('\n' in s for s in states):
                    result = assessment('共%d条\n' % size + '\n'.join(states), kind)
                elif result['total'] is not None and result['total'] != size:
                    result = assessment('', kind)
            signature = (text, states)
            if signature == previous and (result['total'] is not None or result.get('has_future')):
                return result
            previous = signature
        except Exception:
            return dict(assessment('', kind), failed=True)
        await asyncio.sleep(.2)
    return assessment('', kind)


async def job_stat(page: Page, course: dict[str, Any]) -> dict[str, Any]:
    """只读一门课的「已完成任务点: X/Y」，**不深扫**。

    为什么不做深扫：用户口径 —— **平台没显示任务点，就是这门课没有任务点**。
    深扫要逐门进课程、读目录、点作业/考试 tab，一门 10~20 秒；42 门就是十几分钟，
    而收益只是把「`0/0`」换成「`0/0`」。所以这里只做一件事：
    打开课程页 → 等目录 frame 出现 → 读顶部那行统计 → 立刻走。

    读不到（课程页打不开 / 目录 frame 没出现 / 没有那行文字）时
    返回 `{"scanned": 0}`，界面显示 `-`，**不冒充 0/0**。
    """
    try:
        await chaoxing.open_course(page, course)
    except Exception:  # noqa: BLE001
        return {"job_scanned": 0}
    # 目录 frame 是异步挂载的；给它几秒，见到就读
    stat = None
    for _ in range(12):
        stat = await chaoxing.catalog_job_stat(page)
        if stat is not None:
            break
        await asyncio.sleep(0.8)
    if stat is None:
        return {"job_scanned": 0}
    total = int(stat.get("total") or 0)
    done = int(stat.get("done") or 0)
    return {
        "job_scanned": 1,
        "job_done": done,
        "job_total": total,
        # `0/0` 就是「这课没有任务点」，百分比记 0，界面按 job_total 判文案
        "job_percent": (round(done * 100 / total) if total else 0),
    }


async def deep(page: Page, course: dict[str, Any], on_log=None) -> dict[str, Any]:
    """优先取本轮卡片数据，只在缺进度时读取目录统计。"""
    result = {'chapter_count': 0, 'detail': {}}
    if course.get('courseId') and course.get('job_scanned'):
        await chaoxing._goto(page, course['url'])
        await page.wait_for_selector('li[dataname="zy"], li[dataname="ks"]', state='attached', timeout=10000)
    else:
        await chaoxing.open_course(page, course, force=True)
        stat = await chaoxing.catalog_job_stat(page)
        if stat and 0 <= stat['done'] <= stat['total']:
            done, total = stat['done'], stat['total']
            result.update(job_done=done, job_total=total, job_scanned=1,
                          job_percent=round(done*100/total) if total else 0)
        else:
            nodes = await chaoxing.chapters(page)
            if nodes:
                result['chapter_count'] = len(nodes)
                result['detail']['chapters'] = [sum(bool(n.get('catalog_done')) for n in nodes), len(nodes)]
    for key, tag, hint, kind in [('work','zy','work/list','作业'), ('exam','ks','exam-list','考试')]:
        if on_log:
            on_log('读取' + kind)
        frame = await _tab_frame(page, tag, hint)
        info = await _list_info(frame, kind)
        result['detail'][key] = info
        result[key + '_count'] = info['total']
    return result


# ------------------------------------------------------------------ 落库

UPSERT = """
INSERT INTO course(learner_id, platform, ext_id, clazzid, cpi, name, teacher, url,
                   chapter_count, work_count, exam_count, done_chapters, closed,
                   scanned_at, detail, job_done, job_total, job_percent, job_scanned)
VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(learner_id, ext_id, clazzid) DO UPDATE SET
    job_done=CASE WHEN excluded.job_scanned=1
        THEN excluded.job_done ELSE course.job_done END,
    job_total=CASE WHEN excluded.job_scanned=1
        THEN excluded.job_total ELSE course.job_total END,
    job_percent=CASE WHEN excluded.job_scanned=1
        THEN excluded.job_percent ELSE course.job_percent END,
    job_scanned=MAX(excluded.job_scanned, course.job_scanned),
    name=excluded.name,
    teacher=COALESCE(excluded.teacher, course.teacher),
    url=excluded.url,
    cpi=COALESCE(excluded.cpi, course.cpi),
    chapter_count=CASE WHEN excluded.chapter_count>0
        THEN excluded.chapter_count ELSE course.chapter_count END,
    work_count=CASE WHEN excluded.work_count>=0
        THEN excluded.work_count ELSE course.work_count END,
    exam_count=CASE WHEN excluded.exam_count>=0
        THEN excluded.exam_count ELSE course.exam_count END,
    done_chapters=CASE WHEN excluded.done_chapters>0
        THEN excluded.done_chapters ELSE course.done_chapters END,
    closed=excluded.closed,
    scanned_at=excluded.scanned_at,
    detail=CASE WHEN excluded.detail='{}' THEN course.detail ELSE excluded.detail END
"""


def save_courses(learner_id: int, platform: str, items: list[dict[str, Any]],
                 *, replace: bool = False) -> int:
    """写入课程。`replace=True` 时这是一次「整表替换」：同一事务里把该学习者
    不在本次结果里的旧课程行删掉（每次扫描以课程页为准，旧的不再累积）。

    手动隐藏的课程（`hidden=1`）例外：不在页面结果里也不删，继续隐藏；
    在页面结果里的隐藏课程由 UPSERT 原样保留 hidden 列，不会被放出来。

    `replace` 默认 False：单门深扫（scan_course）只更新这一门，不能把别的课删掉。
    """
    def iv(v, default: int) -> int:
        return default if v is None or v == "" else int(v)

    n = 0
    with db().tx() as c:
        for it in items:
            detail = dict(it.get('detail') or {})
            if detail:
                row = c.execute('SELECT detail FROM course WHERE learner_id=? AND ext_id=? AND clazzid=?',
                                (learner_id, str(it['courseId']), str(it.get('clazzid') or ''))).fetchone()
                old = uj(row[0], {}) if row else {}
                for key in ('work', 'exam'):
                    previous = old.get(key) or {}
                    current = detail.get(key) or {}
                    if not current.get('has_future') and current.get('total') is None and previous.get('checked') and previous.get('total') is not None:
                        detail[key] = dict(previous, stale=True)
                detail['progress_missing'] = not it.get('job_scanned')
            c.execute(UPSERT, (
                learner_id, platform, str(it["courseId"]), str(it.get("clazzid") or ""),
                str(it.get("cpi") or ""), it.get("name") or "", it.get("teacher"),
                it.get("url"), iv(it.get("chapter_count"), 0),
                iv(it.get("work_count"), -1), iv(it.get("exam_count"), -1),
                iv(it.get("done_chapters"), 0), 1 if it.get("closed") else 0, now(),
                j(detail),
                iv(it.get("job_done"), 0), iv(it.get("job_total"), 0),
                iv(it.get("job_percent"), 0), iv(it.get("job_scanned"), 0),
            ))
            n += 1
        if replace:
            keep = {(str(it.get("courseId") or ""), str(it.get("clazzid") or ""))
                    for it in items}
            stale = [int(r["id"]) for r in c.execute(
                "SELECT id, ext_id, clazzid, hidden FROM course WHERE learner_id=?",
                (learner_id,)).fetchall()
                if not int(r["hidden"] or 0)
                and (str(r["ext_id"] or ""), str(r["clazzid"] or "")) not in keep]
            for cid in stale:
                c.execute("DELETE FROM course WHERE id=?", (cid,))
    return n


def courses_of(learner_id: int) -> list[dict[str, Any]]:
    return [dict(r) for r in db().rows(
        "SELECT * FROM course WHERE learner_id=? ORDER BY name", (learner_id,))]


def course_by_id(cid: int) -> dict[str, Any] | None:
    r = db().one("SELECT * FROM course WHERE id=?", (cid,))
    return dict(r) if r else None


# ------------------------------------------------------------------ 扫描入口

async def _scan_async(learner: dict[str, Any], deep_limit: int = 0,
                      on_log=None) -> dict[str, Any]:
    """扫描课程：打开新版「总课程」页，一次读回全部课程 + 任务点进度。

    2026-12-22 按用户要求简化：
      * 只读新版总课程页（mooc2-ans/visit/interaction，见 chaoxing.COURSE_LIST_URL），
        每张课程卡直接带「任务点进度: X/Y %」，页面再用一次
        `/mooc2-ans/mycourse/stu-job-info` 批量取回所有课的完成数；
      * 不再逐门点进课程页，也不再读作业 / 考试；
      * `deep_limit` 仅为兼容旧调用保留，已不再深扫。
    """
    cookies = uj(learner.get("cookies"), [])
    platform = learner.get("platform") or "chaoxing"
    lid = int(learner["id"])
    slot = BrowserSlot(SCAN_SLOT)
    await slot.start()
    try:
        # clean=True：slot96 是所有学习者共用的 profile，先清掉上一个学习者的
        # Cookie 再播当前的，避免串号。
        page = await slot.new_page(chaoxing.COURSE_LIST_URL, cookies, clean=True)
        items = await chaoxing.course_list(page, on_log=on_log)
        if not items:
            return {"ok": False, "error": "课程列表为空（登录态可能失效）", "count": 0}
        # 每次扫描以课程页为准做整表替换：页面上没有的旧课程行直接删掉。
        save_courses(lid, platform, items, replace=True)
        active = [it for it in items if not it.get("closed")]
        with_progress = sum(1 for it in active
                            if it.get("job_scanned") and int(it.get("job_total") or 0) > 0)
        no_points = sum(1 for it in active
                        if it.get("job_scanned") and int(it.get("job_total") or 0) == 0)
        closed_n = len(items) - len(active)
        if on_log:
            on_log(f"课程 {len(items)} 门（未结课 {len(active)}，已结束 {closed_n}）："
                   f"有任务点进度 {with_progress} 门，无任务点 {no_points} 门")
        return {"ok": True, "count": len(items), "with_progress": with_progress,
                "no_task_points": no_points, "closed": closed_n,
                "courses": courses_of(lid)}
    finally:
        await slot.stop()


def refresh_job_progress(learner_id: int, on_log=None) -> dict[str, Any]:
    """兼容旧接口：现在直接走新版总课程页，速度和「扫描课程」一样快。"""
    res = scan_learner(learner_id, 0, on_log=on_log)
    if not res.get("ok"):
        return res
    return {"ok": True, "scanned": res.get("with_progress", 0),
            "total": res.get("count", 0), "courses": res.get("courses", [])}


def scan_learner(learner_id: int, deep_limit: int = 0, on_log=None) -> dict[str, Any]:
    """同步入口（FastAPI 的 def 端点、CLI 都直接调；内部自己起事件循环）。

    `deep_limit` 已废弃（扫描只读新版总课程页），保留参数是为了兼容旧调用。
    """
    learner = db().one("SELECT * FROM learner WHERE id=?", (learner_id,))
    if not learner:
        return {"ok": False, "error": "learner 不存在"}
    # 非阻塞抢锁：这个函数跑在 FastAPI 的同步线程池里，若阻塞等锁，
    # 连点几次「深扫」就有几个线程各睡几分钟，把默认 40 个 worker 占满，
    # 整个面板（含 /api/stats）跟着卡死。
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "error": "已有扫描任务在跑，等它结束"}
    try:
        return asyncio.run(_scan_async(dict(learner), deep_limit=deep_limit, on_log=on_log))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        _LOCK.release()


def scan_course(course_id: int, on_log=None) -> dict[str, Any]:
    """只深扫一门课（用户在列表里点「扫描」时用）。"""

    async def run(learner: dict[str, Any], course: dict[str, Any]) -> dict[str, Any]:
        slot = BrowserSlot(SCAN_SLOT)
        await slot.start()
        try:
            page = await slot.new_page(course.get("url") or chaoxing.COURSES_URL,
                                       uj(learner.get("cookies"), []))
            d = await deep(page, course, on_log=on_log)
            save_courses(int(learner["id"]), learner.get("platform") or "chaoxing",
                         [{**{"courseId": course["ext_id"], "clazzid": course["clazzid"],
                              "cpi": course["cpi"], "name": course["name"],
                              "url": course["url"]}, **d}])
            if on_log:
                on_log(f"{course['name']}: 节 {d['chapter_count']} / "
                       f"作业 {d['work_count']} / 考试 {d['exam_count']}")
            return {"ok": True, **d}
        finally:
            await slot.stop()

    course = course_by_id(course_id)
    if not course:
        return {"ok": False, "error": "course 不存在"}
    learner = db().one("SELECT * FROM learner WHERE id=?", (course["learner_id"],))
    if not learner:
        return {"ok": False, "error": "learner 不存在"}
    # 非阻塞抢锁：这个函数跑在 FastAPI 的同步线程池里，若阻塞等锁，
    # 连点几次「深扫」就有几个线程各睡几分钟，把默认 40 个 worker 占满，
    # 整个面板（含 /api/stats）跟着卡死。
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "error": "已有扫描任务在跑，等它结束"}
    try:
        return asyncio.run(run(dict(learner), course))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        _LOCK.release()


# ------------------------------------------------- 异步扫描任务（界面日志小窗用）

JOBS: dict[str, dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()
_JOB_MAX = 40          # 最多留多少个已结束的 job（running 的永远不删）
_job_seq = 0


def _job_new(kind: str, title: str) -> str:
    """开一个 job。id 用进程内自增序号，不用「毫秒取模 + len(JOBS) 取模」——
    后者在同一毫秒内连点两次会撞 id，后开的覆盖前一个，前端轮询旧 id 看到的是别人的进度。"""
    global _job_seq
    with _JOBS_LOCK:
        _job_seq += 1
        job_id = f"{kind}-{_job_seq}"
        JOBS[job_id] = {"id": job_id, "kind": kind, "title": title,
                        "state": "running", "lines": [], "result": None,
                        "started_at": now()}
        # 超出上限时按开始时间从旧到新清，只清已结束的
        if len(JOBS) > _JOB_MAX:
            dead = sorted((v["started_at"], k) for k, v in JOBS.items()
                          if v["state"] != "running")
            for _, k in dead[:len(JOBS) - _JOB_MAX]:
                JOBS.pop(k, None)
    return job_id


def _job_log(job_id: str, text: str) -> None:
    with _JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        job["lines"].append({"ts": now(), "text": text})
        if len(job["lines"]) > 500:
            del job["lines"][:-500]


def _job_end(job_id: str, result: dict[str, Any]) -> None:
    with _JOBS_LOCK:
        job = JOBS.get(job_id)
        if job:
            job["state"] = "done" if result.get("ok") else "error"
            job["result"] = result
            job["ended_at"] = now()


def job_state(job_id: str) -> dict[str, Any] | None:
    with _JOBS_LOCK:
        job = JOBS.get(job_id)
        return dict(job) if job else None


def start_course_scan(course_id: int) -> dict[str, Any]:
    """后台深扫一门课，返回 job（界面按 job 轮询日志）。"""
    course = course_by_id(course_id)
    if not course:
        return {"ok": False, "error": "course 不存在"}
    job_id = _job_new("scan", f"深扫 {course.get('name') or course_id}")
    _job_log(job_id, f"课程：{course.get('name')}（{course.get('ext_id')}）")

    def run() -> None:
        _job_log(job_id, "准备浏览器…")
        res: dict[str, Any] = {"ok": False, "error": "扫描线程异常退出"}
        try:
            res = scan_course(course_id, on_log=lambda m: _job_log(job_id, m))
            if res.get("ok"):
                _job_log(job_id, f"完成：节 {res.get('chapter_count')} / "
                                 f"作业 {res.get('work_count')} / 考试 {res.get('exam_count')}")
            else:
                _job_log(job_id, f"失败：{res.get('error')}")
        except BaseException as exc:  # noqa: BLE001
            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            try:
                _job_log(job_id, f"失败：{res['error']}")
            except Exception:  # noqa: BLE001
                pass
        finally:
            _job_end(job_id, res)

    threading.Thread(target=run, daemon=True, name=f"scan-{job_id}").start()
    return {"ok": True, "job": job_id, "title": course.get("name")}