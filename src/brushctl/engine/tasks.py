"""任务类型定义与处理器注册表。

扩展新平台 = 在这里加一条 PLATFORM_PRESETS + 必要时加一个 handler，
调度器、网关、号池都不用动。
"""
from __future__ import annotations

import asyncio
import base64
import inspect
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from ..db import db, j, now, uj
from ..farm.browser import BrowserSlot
from ..farm import (answer, chaoxing, cxfix, pdfmod, qbank, quiz, scan,
                    sidebar, video, videoquiz)
from ..farm.driver import keepalive, wait_any_selector
from ..pool.quota import AccountPool, Lease, NoAvailableAccount
from ..protocol.client import (ERRNO_NOT_LOGIN, ERRNO_QUOTA, ERRNO_RISK,
                               DxstError)
from .chapter_completion import ChapterCompletion, plan_chapters

# 只有这几类错误值得换号：额度用尽、风控、登录态失效。
# 参数错、题干解析失败之类的换号也是白试，还会白烧每天几十题的额度。
ROTATE_ERRNOS: frozenset[int] = frozenset({ERRNO_QUOTA, ERRNO_RISK, *ERRNO_NOT_LOGIN})


def _filter_chapter_queue(queue: list[tuple[int, dict[str, Any]]],
                          payload: dict[str, Any]
                          ) -> tuple[list[tuple[int, dict[str, Any]]], list[str], set[str]]:
    """Apply optional title-prefix/ID filters while preserving queue order."""
    only_txt = [str(x).strip() for x in (payload.get("only_chapters") or []) if str(x).strip()]
    only_ids = {str(x).strip() for x in (payload.get("only_chapter_ids") or []) if str(x).strip()}
    if not only_txt and not only_ids:
        return queue, only_txt, only_ids

    def keep(item: tuple[int, dict[str, Any]]) -> bool:
        node = item[1]
        if only_ids and str(node.get("chapter_id") or "") in only_ids:
            return True
        title = str(node.get("txt") or "").strip()
        return any(title.startswith(prefix) for prefix in only_txt)

    return [item for item in queue if keep(item)], only_txt, only_ids


def _chapter_plan_metrics(chapters: list[dict[str, Any]], pending: list[Any],
                          unknown: list[Any], queue: list[tuple[int, dict[str, Any]]],
                          total: int) -> dict[str, Any]:
    catalog_done = sum(chapter.get("skipped") == "catalog_done" for chapter in chapters)
    return {"total": total, "catalog_done": catalog_done,
            "content_confirmed": len(chapters) - catalog_done,
            "to_open": len(queue), "catalog_pending": len(pending),
            "catalog_unknown": len(unknown),
            "first_to_open": queue[0][1].get("txt") if queue else None}


def _chapter_result_summary(chapters: list[dict[str, Any]], completed: int,
                            total: int) -> dict[str, Any]:
    skipped = sum(bool(chapter.get("skipped")) for chapter in chapters)
    unsupported = [chapter for chapter in chapters if chapter.get("unsupported")]
    left = [chapter for chapter in chapters if not chapter.get("ok") and not chapter.get("unsupported")]
    return {"skipped": skipped, "unsupported_chapters": unsupported, "left_chapters": left,
            "unsupported": len(unsupported), "left": len(left), "completed": completed,
            "total_real": max(1, total - len(unsupported)),
            "percent": min(100, completed * 100 // max(1, total - len(unsupported)))}

# 各平台「页面已就绪」的选择器与默认入口，可按需细化
PLATFORM_PRESETS: dict[str, dict[str, Any]] = {
    "chaoxing": {
        "course_url": "https://mooc1.chaoxing.com/visit/interaction",
        "ready": ["#iframe", ".chapter_item", ".chapterText"],
        "exam_ready": ["#questionList", ".questionLi", ".TiMu"],
        "tool": "视频助手",
    },
    "zhihuishu": {
        "course_url": "https://studyvideoh5.zhihuishu.com/stuStudy",
        "ready": [".clearfix.video", "#vjs_container", ".studytime"],
        "exam_ready": [".examPaper", ".question-item"],
        "tool": "视频助手",
    },
    "welearn": {
        "course_url": "https://welearn.sflep.com/student/StudyCourse.aspx",
        "ready": ["et-item[uuid]", ".course-list"],
        "exam_ready": [".question", ".paper"],
        "tool": "视频助手",
    },
    "ouchn": {
        "course_url": "https://lms.ouchn.cn/course",
        "ready": [".activity-item", "[ng-controller]"],
        "exam_ready": [".exam-question", "[ng-controller*=Exam]"],
        "tool": "视频助手",
    },
}


@dataclass
class TaskCtx:
    task_id: int
    kind: str
    payload: dict[str, Any]
    learner: dict[str, Any]
    slot: BrowserSlot
    pool: AccountPool
    events: list[dict[str, Any]] = field(default_factory=list)
    live: bool = False   # True 时事件立即落库，面板可以边跑边看
    _progress_sig: tuple | None = field(default=None, repr=False, compare=False)
    _progress_data: str | None = field(default=None, repr=False, compare=False)
    _progress_written_at: float = field(default=0.0, repr=False, compare=False)
    _db_tasks: set[asyncio.Task] = field(default_factory=set, repr=False, compare=False)
    _db_tail: asyncio.Task | None = field(default=None, repr=False, compare=False)
    _dup: dict[str, int] = field(default_factory=dict, repr=False, compare=False)
    lease_owner: str | None = None

    @property
    def platform(self) -> str:
        return str(self.learner.get("platform") or self.payload.get("platform") or "")

    def log(self, message: str, level: str = "info", code: str | None = None,
            data: Any = None) -> None:
        # 同一条警告在一次任务里会随「这一节重试几轮」重复出现，面板上就成了
        # 一模一样的黄字刷屏。只留第一条，结尾再补一句「共出现 N 次」。
        if level in ("warn", "error"):
            seen = self._dup.get(message, 0) + 1
            self._dup[message] = seen
            if seen > 1:
                return
        ev = {"level": level, "code": code, "message": message,
              "data": data, "ts": now()}
        if self.live and self.task_id:
            self._schedule_db(_insert_event, self.task_id, self.slot.index if self.slot else None, ev)
        else:
            self.events.append(ev)

    def _schedule_db(self, fn, *args) -> None:
        """Run synchronous SQLite work off-loop in FIFO order."""
        prev = self._db_tail

        async def _run() -> None:
            if prev is not None:
                try:
                    await prev
                except BaseException:
                    pass
            await asyncio.to_thread(fn, *args)

        task = asyncio.create_task(_run())
        self._db_tail = task
        self._db_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._db_tasks.discard(t)
            if self._db_tail is t:
                self._db_tail = None

        task.add_done_callback(_done)

    async def flush_db(self) -> None:
        while self._db_tasks:
            await asyncio.gather(*tuple(self._db_tasks), return_exceptions=True)

    def progress(self, data: dict[str, Any]) -> None:
        """节流持久化进度；阶段/章节/5% 桶变化立即写，其他每秒最多一次。"""
        if not self.task_id:
            return
        payload = j(data)
        pct = data.get("percent")
        sig = (data.get("stage"), data.get("chapter"),
               int(pct // 10) if isinstance(pct, (int, float)) else None)
        stamp = now()
        key_changed = sig != self._progress_sig
        if (payload == self._progress_data and not key_changed) or (not key_changed and stamp - self._progress_written_at < 1.0):
            return
        sql = "UPDATE task SET progress=?, updated_at=? WHERE id=?"
        params = (payload, stamp, self.task_id)
        if self.lease_owner is not None:
            sql += " AND state='running' AND lease_owner=?"
            params += (self.lease_owner,)
        self._progress_data = payload
        self._progress_written_at = stamp
        self._progress_sig = sig          # 无论 live 与否都要记；否则非 live 时恒「变了」
        self._schedule_db(db().exec, sql, params)
        if not self.live or not key_changed:
            return
        self._schedule_db(_insert_event, self.task_id, self.slot.index if self.slot else None,
                          {"level": "progress",
                           "message": f"{data.get('chapter') or ''}"
                                      f"{' · ' if data.get('chapter') else ''}"
                                      f"进度 {data.get('percent', '')}%",
                           "data": data, "ts": stamp})

    def presets(self) -> dict[str, Any]:
        base = dict(PLATFORM_PRESETS.get(self.platform, {}))
        base.update(self.payload.get("overrides") or {})
        return base


Handler = Callable[[TaskCtx], Awaitable[dict[str, Any]]]
REGISTRY: dict[str, Handler] = {}


class KickedOut(RuntimeError):
    """同一账号在别处登录，被学习通反复踢回首页。

    抛这个而不是普通异常，是为了让调度器把它当成「外部占用」：不烧 attempts、
    不要按 30/60/120 秒的重试节奏硬顶回去（那只会和另一端继续互踢），
    而是往后推一段较长的时间（见 scheduler._retry 的 kick_backoff）。
    """


def _insert_event(task_id: int, slot: int | None, ev: dict[str, Any]) -> None:
    db().exec(
        "INSERT INTO task_event(task_id,slot,level,code,message,data,ts)"
        " VALUES(?,?,?,?,?,?,?)",
        (task_id, slot, ev.get("level", "info"), ev.get("code"), ev.get("message", ""),
         j(ev.get("data")) if ev.get("data") is not None else None, ev.get("ts", now())))


def handler(kind: str) -> Callable[[Handler], Handler]:
    def wrap(fn: Handler) -> Handler:
        REGISTRY[kind] = fn
        return fn
    return wrap


# ---------------------------------------------------------------- 号池轮转

async def with_pool(ctx: TaskCtx, fn: Callable[[Lease], Awaitable[Any]],
                    max_rotate: int | None = None) -> Any:
    """借号 → 执行 → 换号重试。号池空则抛 NoAvailableAccount（任务转 blocked）。

    两个不变量：
      * **无论如何都要归还 lease**。`protocol.client` 已把 httpx 网络异常包成
        `DxstError`，但归还仍走 `finally` —— 漏一条路径这个号就永久卡在 `_inflight`。
      * 非额度类错误不无限换号：号池只有个位数账号，把每个都试一遍没有意义，
        还白白消耗 `daily_used`。

    `max_rotate` 不传就用 `pool.max_rotate`（以前调用点硬编码 3，
    配置里改成 1 或 5 都不生效）。
    """
    if max_rotate is None:
        max_rotate = get_config_max_rotate()
    tried: set[int] = set()
    last: Exception | None = None
    last_errno: int | None = None

    async def _maybe_await(value):
        return await value if inspect.isawaitable(value) else value

    async def _acquire():
        # 优先用 *_async 版本：号池的 sqlite 读写不能跑在事件循环里
        fn = getattr(ctx.pool, "acquire_async", None)
        return await _maybe_await(fn(exclude=tried) if fn else ctx.pool.acquire(exclude=tried))

    async def _release(lease, errno):
        fn = getattr(ctx.pool, "release_async", None)
        return await _maybe_await(fn(lease, errno) if fn else ctx.pool.release(lease, errno))

    for attempt in range(max(1, max_rotate)):
        lease = await _acquire()
        tried.add(lease.account_id)
        keep_rotating = False
        release_errno: int | None = None  # 中性默认：取消/异常回收不算账号失败
        try:
            result = await fn(lease)
        except DxstError as exc:
            last, last_errno = exc, exc.errno
            release_errno = exc.errno
            ctx.log(f"账号 {lease.label} errNo={exc.errno}，换号重试",
                    level="warn", code="pool_rotate")
            keep_rotating = exc.errno in ROTATE_ERRNOS and attempt + 1 < max_rotate
        except Exception:
            release_errno = -1
            raise
        else:
            release_errno = 0
            return result
        finally:
            await _release(lease, release_errno)
        if not keep_rotating:
            break

    if last is not None and last_errno in ROTATE_ERRNOS:
        # 所有号都撞到额度/风控/掉线 —— 这是号池层面的枯竭，任务该 blocked
        raise NoAvailableAccount(str(last)) from last
    if last is not None:
        raise last
    raise NoAvailableAccount("轮转耗尽")


# ---------------------------------------------------------------- handlers

@handler("solve_once")
async def solve_once(ctx: TaskCtx) -> dict[str, Any]:
    """纯协议解题：不进浏览器，只烧号池额度。"""
    p = ctx.payload
    question = p.get("question") or {}
    image = base64.b64decode(p["image_b64"]) if p.get("image_b64") else None

    async def run(lease: Lease) -> dict[str, Any]:
        resp = (lease.client().solve_exercise(question, image)
                if question else lease.client().picsearch(image or b""))
        if not resp.ok:
            raise DxstError(resp.errno, "solve failed", resp.raw)
        ctx.log(f"账号 {lease.label} 命中", data={"errno": resp.errno})
        return {"answer": resp.data, "account": lease.label}

    return await with_pool(ctx, run, get_config_max_rotate())


@handler("brush_plugin")
async def brush_course(ctx: TaskCtx) -> dict[str, Any]:
    """插件面板路径：预置设置 → 打开课程页 → 点「视频助手」→ 盯进度。

    不走任何搜题 HTTP 接口：视频播放是插件自己对 DOM 的操作，
    我们只负责把插件 UI 解锁（写 storage）并点它自己的按钮。

    保留这条路径的理由：直连驱动（`brush`）依赖学习通的 DOM 结构，
    平台改版时最先坏的就是它；插件自己是作者维护的，反而更抗改版。
    直连刷不动的时候，用这个兜底。
    """
    p = ctx.payload
    preset = ctx.presets()
    url = p.get("url") or preset.get("course_url")
    if not url:
        raise ValueError(f"平台 {ctx.platform} 没有 course_url，也没在 payload 里给")

    page = await ctx.slot.new_page(url, uj(ctx.learner.get("cookies"), []), clean=True)
    ctx.log(f"已打开 {url}", data={"slot": ctx.slot.index})

    seeded = await sidebar.seed_settings(ctx.slot, p.get("settings"))
    ctx.log(f"插件设置已预置 {len(seeded)} 项", data=seeded)
    if p.get("fake_login", True):
        r = await sidebar.fake_login(ctx.slot, uname=str(ctx.learner.get("label") or "brushctl"))
        ctx.log(f"解锁插件 UI：{r.get('ok')}", data=r, level="info" if r.get("ok") else "warn")

    hit = await wait_any_selector(page, preset.get("ready", ["body"]),
                                  int(p.get("ready_timeout_ms", 90_000)))
    if hit:
        ctx.log(f"课程页就绪，命中选择器 {hit}")
    else:
        ctx.log("课程页选择器全部超时，继续尝试（可能只是改版）", level="warn")

    hosts = await sidebar.wait_sidebar(page, int(p.get("sidebar_timeout_ms", 30_000)))
    tools = await sidebar.tool_names(page)
    ctx.log(f"SideBar 挂载 {len(hosts)} 个宿主，工具 {tools}", data={"tools": tools})
    if not tools:
        raise RuntimeError("SideBar 没出现刷课工具（不在课程页 / 平台未支持 / 面板未解锁）")

    tool = str(p.get("tool") or "视频助手")
    click = await sidebar.click_tool(page, tool)
    ctx.log(f"「{tool}」面板已打开" if click.get("ok") else f"点不到「{tool}」",
            data=click, level="info" if click.get("ok") else "warn")
    if not click.get("ok"):
        raise RuntimeError(f"点不到「{tool}」，可点工具只有 {tools}")

    ka = await keepalive(page, 20.0)
    duration = float(p.get("duration_s", 1800))
    step = float(p.get("probe_every_s", 20))
    elapsed = 0.0
    last_state: dict[str, Any] = {}
    try:
        while elapsed < duration:
            await asyncio.sleep(step)
            elapsed += step
            last_state = await sidebar.read_progress(ctx.slot)
            view = await sidebar.read_state(page)
            ctx.log(f"运行中 {int(elapsed)}/{int(duration)}s", level="debug",
                    data={"storage": last_state, "ui": view.get("text", "")[:160],
                          "url": view.get("url", "")})
            if p.get("stop_when_done") and last_state.get("brushDone"):
                ctx.log("插件报告已完成，提前收工")
                break
    finally:
        ka.cancel()

    if p.get("keep_page", False):
        return {"url": page.url, "tools": tools, "last_state": last_state}
    await page.close()
    return {"url": url, "tool": tool, "tools": tools, "duration_s": duration,
            "last_state": last_state}


@handler("brush")
async def brush(ctx: TaskCtx) -> dict[str, Any]:
    """刷课：视频 + （可选）章节测试，直接驱动学习通自己的播放器。

    payload:
      course_id:   `course` 表主键（界面选课后带过来，最常用）
      course:      课程名关键字（没给 course_id 时用）
      rate:        倍速，默认 1.0（平台对倍速有限制，别默认开高；
                   想快就显式传 1.5，实测会被 detect 判为异常观看）
      do_chapter_test: 是否顺带做章节测试（默认 False）
      keep_page:   跑完不关页面（调试用）

    目录从第一节刷到最后一节，不设节数上限、不设单节时长上限：
    一节播多长就守多长（45 分钟的长视频也一样），播完才走下一节。
    """
    p = ctx.payload
    platform = ctx.platform or "chaoxing"
    if platform != "chaoxing":
        # PLATFORM_PRESETS 里有 4 个平台的入口 URL，但真正实现的只有学习通：
        # 课程发现 / 章节解析 / 任务点识别全是 chaoxing.* 里的逻辑。
        # 与其拿学习通的选择器去戳别的平台、最后报一个看不懂的超时，
        # 不如在这里说清楚。
        raise RuntimeError(
            f"「刷课」目前只实现了学习通（chaoxing），这个学习者是 {platform}。"
            "多平台还停留在 PLATFORM_PRESETS 的入口配置阶段，没有对应的讲师实现")

    rate = float(p.get("rate", 1.0))
    do_test = bool(p.get("do_chapter_test", False))

    # 把槽位认给这个学习者：换人才清登录态，同一个人后续重开页面沿用同一会话。
    # 每清一次 Cookie 在学习通眼里就是"又一台设备登录"，会被它自己的 detect 踢回来。
    await ctx.slot.claim(ctx.learner.get("id"))
    page = await ctx.slot.new_page(chaoxing.COURSES_URL, uj(ctx.learner.get("cookies"), []))
    try:
        return await _brush_on_page(ctx, page, rate=rate, do_test=do_test)
    finally:
        if not ctx.payload.get("keep_page", False):
            try:
                await page.close()
            except Exception:  # noqa: BLE001  取消时页面可能已经在关
                pass


async def _brush_on_page(ctx: TaskCtx, page, rate: float, do_test: bool,
                         payload: dict[str, Any] | None = None) -> dict[str, Any]:
    p = payload or ctx.payload
    course = await _resolve_course(ctx, page)
    ctx.log(f"课程：{course['name']}（{course.get('ext_id') or course.get('courseId')}）",
            data={k: course.get(k) for k in ("courseId", "clazzid", "cpi", "ext_id")})

    await chaoxing.open_course(page, course)
    nodes = await chaoxing.chapters(page)
    if not nodes:
        raise RuntimeError("没读到目录（章节页可能没加载出来）")

    total = len(nodes)
    completion = ChapterCompletion(ctx.learner.get("id"), course)
    await completion.load()
    pending, unknown, chapters = plan_chapters(nodes, completion)
    queue = pending + unknown

    # 只跑指定的几节（调试/补漏用）。payload:
    #   "only_chapters": ["6.1", "6.2"]        按标题前缀
    #   "only_chapter_ids": ["1279456579"]     按 chapter_id
    # 两种都给时取并集。过滤发生在 plan 之后、执行之前，所以目录判据、
    # 号池盘点、chapter_plan 日志都不受影响。
    before = len(queue)
    queue, only_txt, only_ids = _filter_chapter_queue(queue, p)
    if only_txt or only_ids:
        ctx.log(f"只跑指定章节：{', '.join(only_txt) or ''}{' id=' + ','.join(sorted(only_ids)) if only_ids else ''}"
                f"（从 {before} 节里筛出 {len(queue)} 节）",
                code="chapter_filter",
                data={"only_chapters": only_txt, "only_chapter_ids": sorted(only_ids),
                      "before": before, "after": len(queue)})

    completed_so_far = len(chapters)
    plan = _chapter_plan_metrics(chapters, pending, unknown, queue, total)
    first = plan["first_to_open"]
    ctx.log(f"目录共 {total} 节，目录已完成 {plan['catalog_done']} 节，内容页曾确认 {plan['content_confirmed']} 节，"
            f"待打开 {plan['to_open']} 节" + (f"，先打开 {first}" if first else ""),
            code="chapter_plan", data=plan)

    if queue and do_test and not ctx.payload.get("bank_only"):
        # stats 读 sqlite，打成 to_thread 版别卡事件循环（老版号池全是同步调用）
        stats_fn = getattr(ctx.pool, "stats_async", None)
        st = await (stats_fn() if stats_fn else asyncio.to_thread(ctx.pool.stats))
        if st.get("exhausted"):
            ctx.log("搜题酱号池额度已用尽 —— 章节测验只用题库作答，"
                    "题库缺的题会存草稿不交卷（去「号池」页加号或等额度重置）",
                    level="warn", code="pool_exhausted")

    # 一节最多重试几轮：学习通在页面被判「后台」时会把 cards 里的 iframe 和
    # .ans-attach-ct 整块清空（页面 URL 仍是 studentstudy），这时重开这一节就能
    # 拿回内容。重试不烧任务级 attempts，只在节内重来。
    #
    # `chapter_retry` 是**额外重试次数**，总轮数 = 它 + 1（首次打开算一轮）。
    # 2026-12-10 用户要求改成「总共 2 次」→ 默认 1（首次 + 1 次重试）。
    # 原先默认 2（共 3 轮）会让卡住的节多耗一轮十几分钟的等待。
    per_chapter = int(ctx.payload.get("chapter_retry", 1) or 0) + 1
    kick_wait = float(ctx.payload.get("kick_wait", 90) or 90)
    # 被学习通判定「账号在别处登录」的次数。同一账号被踢是**整门课级**的故障：
    # 继续往下开下一节，只会和另一端反复互顶，两头都刷不动。所以连着被踢到
    # 阈值就把这门课让出去（回 queued、推迟一段时间再来），而不是硬刷。
    kicks = 0
    kick_limit = int(ctx.payload.get("kick_limit", 2) or 0)
    details: list[dict[str, Any]] = []

    async def _open_again(target: dict[str, Any]) -> bool:
        """必要时先恢复课程目录，再打开指定章节。"""
        if chaoxing.catalog_frame(page) is None:
            await chaoxing.open_course(page, course)
        return await chaoxing.open_chapter(page, target)

    for idx, node in queue:
        ctx.progress({"course": course["name"], "index": idx, "total": total,
                      "completed": completed_so_far,
                      "chapter": node["txt"], "t": 0, "dur": 0, "percent": 0,
                      "stage": "打开章节"})
        if not await _open_again(node):
            ctx.log(f"点不开 {node['txt']}，跳过", level="warn")
            chapters.append({"index": idx, "chapter": node["txt"], "ok": False, "left": "打开失败"})
            continue

        mark = await chaoxing.marks(page)
        if mark.get("limit_tip"):
            ctx.log(f"平台提示：{mark['limit_tip']}", level="warn")

        # 这一节可能分页摆放多个任务点：`1视频` / `2章节测验`。
        # 不点第 2 个标签，cards 里就只有视频，`.ans-attach-ct` 看不到测验，
        # 目录却永远挂着「1 个待完成任务点」。先探一下有哪些页。
        tabs = await chaoxing.chapter_tabs(page)
        tab_names = [t.get("text") or f"#{t.get('index')}" for t in tabs]
        # 判据 = 分页名里有「测验/作业」**或** cards 里有 quiz 类型的任务点。
        # 只看分页名会漏掉「整节就是一个测验、分页名只叫 1」的那种（实测
        # 「国家安全教育」9.5 章节测试就是这样，扫题 47 节全判成无测验）。
        has_test_tab = await chaoxing.has_quiz_attach(page)
        if len(tabs) > 1:
            ctx.log(f"{node['txt']}：本节有 {len(tabs)} 个分页（{', '.join(tab_names)}）",
                    data={"tabs": tabs}, level="debug")

        # 「这一节到底做完没有」只认目录页。
        # cards 里的 ans-job-finished 是前端按观看时长立刻渲染的假标记
        # （页面加载 0.6 秒就恒真），用它会把没播过的课全判成已完成。
        cst = await chaoxing.chapter_state(page, str(node.get("chapter_id") or ""))
        catalog_ok = ChapterCompletion.confirmed_by_catalog(cst)
        if catalog_ok:
            # 这条路径还没读内容页，没有「看到几个任务点」可言 —— 不传
            # `attaches`，让 `record()` 直接采信目录的判定（目录是权威源）。
            completion.record(node, page, {"done": True})
            ctx.log(f"{node['txt']}：目录确认已完成（无待完成任务点），跳过",
                    data={"catalog": cst})
            chapters.append({"index": idx, "chapter": node["txt"], "ok": True,
                             "skipped": "catalog_confirmed"})
            completed_so_far += 1
            continue

        if mark.get("done"):
            # cards 说达标 ≠ 这节做完。视频看够 90% 但章节测验没交，cards 照样
            # 挂 ans-job-finished，目录却还写着「1 个待完成任务点」。这时**不能**
            # 跳过，得走下去把测验做掉。
            ctx.log(f"{node['txt']}：cards 报告已达标，但目录仍有"
                    f"{cst.get('pending') if cst else '?'}个待完成任务点 —— 继续处理",
                    level="warn", code="catalog_disagree",
                    data={"cards": mark.get("task_text"), "catalog": cst})

        finished = False
        aborted = False
        skip_reason: str | None = None   # 目录直接判完成时填，落进 chapters[]
        # 「这一节没做完」的人话说明。默认为空，只有确实查明原因时填 ——
        # 以前一律写「未完成」，用户看不出到底是平台没记、还是脚本做不了。
        # 单独放 `note` 字段，不动 `left`：`left` 是「未完成 / 需手动完成」这类
        # 短标签，已被面板与统计逻辑按值判断，不能塞句子进去。
        left_note = ""
        # 本轮到底有没有**替平台干活**（播了视频 / 翻完 PDF / 点了外链 / 交了卷）。
        # 只有干过活才值得等平台记账（`_catalog_settle` 默认 8×12=96 秒）；
        # 纯「打开看了一眼、内容页什么都没有」的节等下去不会有任何变化。
        did_work = False
        atts: list[dict[str, Any]] = []   # 供测验之后的完成度补核对用（见下面 elif）
        # 本地播到末尾、服务端死活不认的 attach。这些点如果还留在 todo 里，
        # 每轮重开都会整段重播一遍（实测 4.3/5.1 各多播 1~2 遍），所以一旦
        # 补尾也救不回来就把它们从 todo 摘掉，交给下一轮任务再试。
        stuck: set[str] = set()
        # 当前停在哪一页（用于「切回任务点所属分页」）。0 = 未知/单页。
        _cur_tab = [0]
        for attempt in range(per_chapter):
            if attempt:
                ctx.log(f"{node['txt']}：任务点没做完，重开这一节再来（第 {attempt + 1} 轮）",
                        level="warn", code="chapter_retry")
                if not await _open_again(node):
                    break

            # 按任务点逐个来，而不是「这一节找个视频播一下」：
            # 一节可能挂 2~4 个视频（iframe URL 完全相同）、以及 PDF/PPT、直播回放。
            # 先确保当前分页上真的有任务点，再谈「有没有」。
            #
            # 超星一节可以分页：`1学习目标 / 2视频 / 3章节测验`。打开章节时
            # 默认激活的是「学习目标」页，那一页 cards 里一个 `.ans-attach-ct`
            # 都没有 —— 任务点在「视频」页里。不切过去就判「读不到任务点」，
            # 实测「创新思维训练」24 节全被跳过，一节视频都没播。
            # ⚠️ 必须遍历**所有**分页，不能只切到第一个有任务点的分页。
            # 超星可以给一节拆 N 个分页、每页各挂一个任务点。实测
            # 「国家安全教育」7.2：6 个分页，第 5 页一个已完成视频、
            # **第 6 页一个未完成视频** —— `ensure_attach_tab()` 在第 5 页就
            # 返回了，第 6 页的视频从来没被打开，现象就是「7.2 明明有视频却不刷」。
            tab_pages = await chaoxing.media_tabs(page)
            if len(tab_pages) > 1:
                ctx.log(f"{node['txt']}：{len(tab_pages)} 个分页有任务点（"
                        + "、".join(f"{p['tab']}:{p['text'][:10] or '无标题'}"
                                    for p in tab_pages) + "）",
                        level="debug", code="attach_tabs",
                        data={"pages": [{"tab": p["tab"], "text": p["text"],
                                         "n": len(p["atts"])} for p in tab_pages]})
            atts = [a for p in tab_pages for a in p["atts"]]
            if not atts:
                mark_txt = (mark.get("task_text") or "").strip()
                # `attach_frames` 已经轮询过一轮渲染（默认 12 秒、且要求 cards 页
                # `readyState === 'complete'` + `mArg.attachments` 明确为空），
                # 上面又把所有分页都探过一遍 —— 到这里「没有任务点」基本是真的。
                #
                # ⚠️ 这里必须先回目录页把 `cst` 读出来。打开章节之后内容页
                # 会把目录 iframe 顶掉，`chapter_state()` 返回 **None** ——
                # 而 None 的 `.get("pending")` 是 0。2026-12-04 那次回归就是
                # 栽在这里：`pending == 0` 被当成「没有待完成任务点」，
                # 「创新思维训练」24 节全部写成「整节任务点已完成 ✓」，
                # 实际一节视频都没播。判据只能是
                # `confirmed_by_catalog(cst)`（要求挂 icon_yiwanc 且 pending<=0），
                # 它对 None 返回 False。
                if cst is None:
                    cst = await _catalog_once(page, course, node)
                catalog_ok = ChapterCompletion.confirmed_by_catalog(cst)
                quizzes = await chaoxing.quiz_tab_count(page)
                gap = chaoxing.catalog_vs_attaches(cst, 0, quizzes)
                # 日志级别要分情况，别一律 warn：
                #   * 目录确认完成（黄点节点开就绿的那种正常结局）→ debug
                #   * 读不到、平台也没记完成                          → warn
                # 2026-12-11 实测：29 节排队里有 26 个黄点，每节点开一次
                # 就变绿了，却硬打三条黄字（attach_missing / cards_wiped /
                # chapter_retry）。用户看到的就是「一大堆黄色错误日志，
                # 实际是完成了的」。
                if catalog_ok:
                    ctx.log(f"{node['txt']}：点开即完成（目录无待完成任务点）",
                            data={"catalog": cst, "gap": gap}, level="debug")
                    finished = True
                    skip_reason = "catalog_confirmed"
                    break
                ctx.log(f"{node['txt']}：内容页读不到任务点"
                        + (f"（cards：{mark_txt}）" if mark_txt else "")
                        + (f"（目录待完成 {int((cst or {}).get('pending') or 0)}"
                           f"/{gap['expected'] or 0}，测验分页 {quizzes} 个）"
                           if (cst or {}).get("has_counters")
                           else "（目录没有任务点计数器）")
                        + " → 记下未完成，本节不再重开",
                        level="warn", code="attach_missing",
                        data={"marks": mark, "catalog": cst,
                              "catalog_ok": False, "gap": gap})
                # ── 这里原来是一条 `continue`，会重开这一节再来一轮。实测重开
                # 对「内容页就是没有任务点」的节零收益：2026-12-10 在
                # 4.1 疯狂的数字货币 上点开后原页面不动 24 秒，目录 6/12/18/24s
                # 四次采样全是 pending 2/2，最终重载依旧 2/2；空内容节同理。
                # 重开只是把 `chapter_retry` 烧完、每轮再付一次 60 秒级的导航。
                #
                # 唯一**值得**重开的情况是平台把 cards 整块清空了（页面被判后台
                # 时 lenovo 会卸载 iframe 与 `.ans-attach-ct`，URL 仍是
                # studentstudy）。那种情况能用 `cards_alive` 认出来，重开确实
                # 能拿回内容；否则一律记下来交给下一轮任务。
                if not await chaoxing.cards_alive(page):
                    ctx.log(f"{node['txt']}：内容区被平台清空（判为后台），重开这一节",
                            level="warn", code="cards_wiped")
                    continue
                left_note = ("内容页没有任务点，平台未记完成" if gap["gap"] == 0
                             else f"内容页缺 {gap['gap']} 个任务点，平台未记完成")
                break
            # work/exam（章节测验、作业）不在这里动，交给 _chapter_test 专门处理。
            # 若把它们算进 `todo`，循环体对 work 只会 `continue`，`todo` 永不空、
            # `finished` 永远 False，白白重开这一节 N 轮。
            todo = _pending_media(atts)
            left_all = [a for a in atts if not a["fin"]]
            if left_all:
                ctx.log(f"{node['txt']}：任务点 {len(atts)} 个，未完成 {len(left_all)} 个"
                        f"（{','.join(a['module'] for a in left_all) or '无'}）",
                        data={"attaches": [{"m": a["module"], "fin": a["fin"]} for a in atts]},
                        level="debug")
            if not todo:
                # 剩下的全是测验/作业 —— 重开这一节也没用，先交完再回来核对
                break

            for a in todo:
                # 用全局唯一的 key 判重：`idx` 是**分页内**位置，三页各 1 个
                # attach 时全是 0，用 idx 会让不同的任务点互相覆盖。
                ak = a.get("key") or str(a["idx"])
                if ak in stuck:
                    continue
                # 任务点属于哪个分页就切回哪一页：`_fr()` 是在**当前页**的
                # cards 里按 idx 找 iframe，切错页会拿到别的视频。
                want_tab = int(a.get("tab") or 0)
                if want_tab and want_tab != _cur_tab[0]:
                    if await chaoxing.switch_tab(page, want_tab, settle_ms=700):
                        _cur_tab[0] = want_tab
                    else:
                        ctx.log(f"{node['txt']}：切不回分页 {want_tab}，跳过 "
                                f"{a.get('key')}", level="warn", code="tab_return_failed")
                        continue
                mod = a["module"]
                # tag 带上分页号，否则「3 个分页各 1 个视频」的日志全是
                # `video#0`，根本分不清在处理哪一个（实测踩过）。
                tag = f"{node['txt']}·{mod}#{ak}"

                # 按任务点重新解析 frame：平台会重载 attach 里的 iframe，先前的
                # Frame 对象会失效，用 idx 重新取才拿得回同一个任务点。
                async def _fr(i=a["idx"]):
                    return await chaoxing.attach_frame_at(page, i)

                async def _fin(i=a["idx"]):
                    return await chaoxing.attach_fin(page, i)

                if mod in ("video", "live"):
                    fr = a["frame"] or await _fr()
                    if fr is None:
                        # iframe 可能还没挂上，给它一点时间
                        for _ in range(10):
                            await asyncio.sleep(1.0)
                            fr = await _fr()
                            if fr is not None:
                                break
                    if fr is None:
                        ctx.log(f"{tag}：iframe 一直没挂上", level="warn")
                        continue
                    srv = a.get("server") or {}
                    if srv.get("isPassed"):
                        ctx.log(f"{tag}：服务端已确认通过"
                                f"（{srv.get('playTime')}s/{srv.get('attDuration')}s），跳过",
                                data={"server": srv}, level="info")
                        continue
                    # 超星直播模块的 iframe 是直播卡片，不是播放器。卡片标记
                    # 「可回放」时，点开会由平台打开 live-rk 回放弹窗；实际
                    # video 在弹窗自己的 frame 树中，所以复用视频控制器前先
                    # 找到这个真实播放器。没有回放时不创建弹窗、不伪造完成。
                    live_popup = None
                    if mod == "live":
                        try:
                            live_state = await fr.evaluate("""() => ({
                              replay: /可回放/.test(document.querySelector('.liveStatus')?.innerText || '') ||
                                      /可回放/.test(document.querySelector('.liveCard')?.innerText || ''),
                              title: (document.querySelector('.live-tit')?.innerText || '').trim().slice(0, 80)
                            })""")
                        except Exception:
                            live_state = {"replay": False, "title": ""}
                        if not live_state.get("replay"):
                            ctx.log(f"{tag}：直播暂无回放，保留未完成", level="warn",
                                    code="live_no_replay", data={"title": live_state.get("title")})
                            continue
                        try:
                            async with page.expect_popup(timeout=12_000) as popup_info:
                                await fr.locator("a.liveHref").click(timeout=8_000)
                            live_popup = await popup_info.value
                            await live_popup.wait_for_load_state("domcontentloaded", timeout=20_000)
                            async def _live_player_frame(timeout_ms=3000):
                                deadline_ = asyncio.get_running_loop().time() + timeout_ms / 1000
                                while asyncio.get_running_loop().time() < deadline_:
                                    for candidate_ in live_popup.frames:
                                        try:
                                            has_video_ = await asyncio.wait_for(
                                                candidate_.evaluate("() => !!document.querySelector('video')"), 1.5)
                                            if has_video_:
                                                return candidate_
                                        except Exception:
                                            continue
                                    await asyncio.sleep(0.3)
                                return None
                            player = None
                            deadline = asyncio.get_running_loop().time() + 30
                            while asyncio.get_running_loop().time() < deadline and player is None:
                                for candidate in live_popup.frames:
                                    try:
                                        has_video = await asyncio.wait_for(candidate.evaluate(
                                            "() => !!document.querySelector('video')"), 1.5)
                                        if has_video:
                                            player = candidate
                                            break
                                    except Exception:
                                        continue
                                if player is None:
                                    await asyncio.sleep(0.5)
                            if player is None:
                                ctx.log(f"{tag}：回放页已打开，但没有找到播放器", level="warn",
                                        code="live_player_missing")
                                await live_popup.close()
                                continue
                            fr = player
                            ctx.log(f"{tag}：已打开官方直播回放播放器",
                                    level="info", code="live_replay_open",
                                    data={"title": live_state.get("title")})
                        except Exception as exc:
                            if live_popup is not None:
                                try:
                                    await live_popup.close()
                                except Exception:
                                    pass
                            ctx.log(f"{tag}：打开直播回放失败（{type(exc).__name__}）",
                                    level="warn", code="live_replay_open_failed")
                            continue
                    st = await video.state(fr) or {}
                    if not st:
                        # 延迟加载的任务点：等它内部 video 出现
                        for _ in range(10):
                            await asyncio.sleep(1.0)
                            fr = (await _live_player_frame(2000) if live_popup is not None
                                  else await _fr())
                            if fr is None:
                                continue
                            st = await video.state(fr) or {}
                            if st:
                                break
                    if not st:
                        ctx.log(f"{tag}：这个任务点里没有 video（可能是回放/结构不同）",
                                level="warn")
                        if live_popup is not None:
                            await live_popup.close()
                        continue
                    dur, t = float(st.get("dur") or 0), float(st.get("t") or 0)
                    srv = a.get("server") or {}
                    # ⚠️ 两条「跳过重播」的判据都必须以服务端为准。
                    #
                    # 老代码写的是 `dur - t <= 10` 与 `srv.ratio >= 0.9`，都比
                    # 服务端的通过线松：实测 ratio 0.9769 / 0.9649 的号
                    # `isPassed` 仍然是 false（服务端按 playTime >= attDuration 判）。
                    # 于是「本地以为播完了」→ 跳过 → 目录仍写未完成 → 重开再跳过，
                    # 一节视频永远悬着。5.7 / 7.6 两节就是这么卡了整晚。
                    if srv.get("isPassed"):
                        if live_popup is not None:
                            await live_popup.close()
                        ctx.log(f"{tag}：服务端已确认通过"
                                f"（{srv.get('playTime')}s/{srv.get('attDuration')}s），跳过",
                                data={"server": srv}, level="info")
                        continue
                    if dur and dur - t <= 1:
                        # 打开这一节时本地就已经在末尾了（上次播完没被平台认）。
                        # 同样不重播：先等记账，不够就补尾，算不算完成交给目录核对。
                        if await _await_server_pass(ctx, page, a["idx"], tag, srv):
                            if live_popup is not None:
                                await live_popup.close()
                            continue
                        stuck.add(ak)
                        if live_popup is not None:
                            await live_popup.close()
                        if await _finish_tail(ctx, page, a["idx"], tag, srv, rate,
                                              _fr, _fin):
                            ctx.log(f"{tag}：已补上末尾缺的那一段，等目录记账",
                                    level="info", code="tail_seek")
                        continue
                    if not dur and srv and _resume_from(srv) is not None:
                        # DOM 读不到时长（preload=none），但服务端已经记了一部分。
                        # 以前这里只要 ratio >= 0.9 就直接跳过 —— 而服务端不认这个
                        # 0.9（实测 0.9769 仍 false），于是跳过等于永远不补。
                        # 现在从服务端记到的位置接着播。
                        at = _resume_from(srv)
                        ctx.log(f"{tag}：DOM 读不到时长，服务端记了 "
                                f"{srv.get('playTime')}s/{srv.get('attDuration')}s，"
                                f"从 {round(at)}s 续播",
                                data={"server": srv}, level="info")
                        await video.seek_to(fr, at)
                    if not dur:
                        # dur 读不到 = 播放器还没拿到源（readyState 低 / 网络没回来）。
                        #
                        # 这里有两条不同的死路，一种是 <video preload="none"> 等 play()
                        # 才取流（PLAY_JS 已补 load()），另一种是 hls.js / xgplayer 这类
                        # 包装播放器：必须点它自己的「大播放按钮」才会把流挂上去，
                        # 只对裸 <video> 调 play() 会 readyState 永远 0、play() 5 秒不返回。
                        # 实测 1.1/1.5/2.1/2.2/2.3 全是第二种，1.2/1.3/1.4 是第一种。
                        # 所以：点播放键 + play() 轮流试几轮，能起播就往下走。
                        for round_ in range(4):
                            pick = await video.pick_video(fr)
                            click = await video.click_play(fr) if round_ % 2 == 0 else {}
                            warm = await video.ensure_playing(fr, rate)
                            if round_ == 0:
                                ctx.log(f"{tag}：dur 还没读到，先点播放键再 play() 试试",
                                        data={"pick": pick, "click": click, "play": warm,
                                              "t": round(t)},
                                        level="debug")
                            for _ in range(6):
                                await asyncio.sleep(1.0)
                                fr2 = (await _live_player_frame(1500) if live_popup is not None
                                       else await _fr())
                                if fr2 is not None:
                                    fr = fr2
                                st2 = await video.state(fr) or {}
                                if float(st2.get("dur") or 0) > 0:
                                    st = st2
                                    dur = float(st2.get("dur") or 0)
                                    t = float(st2.get("t") or 0)
                                    break
                            if dur:
                                break
                        if not dur:
                            ctx.log(f"{tag}：播放器没拿到视频源（readyState={st.get('rs')} "
                                    f"networkState={st.get('network')} "
                                    f"mediaError={st.get('media_error')} "
                                    f"src={st.get('source_host') or '—'}），这一轮先跳过去重开",
                                    level="warn", code="media_no_source", data=st)
                            if live_popup is not None:
                                await live_popup.close()
                            continue
                    play = await video.ensure_playing(fr, rate)
                    ctx.log(f"{tag}：{'播放器已就绪' if play.get('ok') else '等待视频加载'} {rate}x",
                            data={"t": round(t), "dur": round(dur), "play": play},
                            level="debug" if play.get("ok") else "warn")

                    def _tick(s, n=node["txt"], i=idx, name=tag):
                        d = float(s.get("dur") or 0)
                        pct = int(round(float(s.get("t") or 0) / d * 100)) if d else 0
                        ctx.progress({"course": course["name"], "index": i,
                                      "total": total, "completed": completed_so_far,
                                      "chapter": n, "attach": name,
                                      "t": round(float(s.get("t") or 0)), "dur": round(d),
                                      "percent": min(pct, 100),
                                      "rate": s.get("rate"),
                                      "stage": "播放中" if s.get("rs", 0) >= 3 and not s.get("paused")
                                      else "等待视频加载"})

                    # 视频中途弹题（.ans-videoquiz）交给 videoquiz 作答。
                    # 不接这个回调时，watch() 只会对平台主动暂停的视频反复 play()，
                    # 45 秒后报 media playback stalled，这一节就白跑了。
                    def _vq_log(msg, _t=tag):
                        ctx.log(f"{_t}·弹题 {msg}", level="debug")

                    # 用 getattr：测试里的 frame 是 object()，没有 .url 属性；
                    # 真 Frame 上有 url，拿不到时退回空串由 answer_one 自己兜。
                    _vq_hook = None
                    if p.get("video_quiz", True):
                        _vq_hook = videoquiz.make_hook(
                            lambda: fr,
                            course_name=course["name"],
                            course_ext=str(course.get("ext_id") or ""),
                            chapter=node["txt"],
                            excise_url=getattr(fr, "url", "") or "",
                            on_log=_vq_log,
                            max_rounds=int(p.get("video_quiz_rounds") or 40))

                    async def _resolve_playback_frame():
                        if live_popup is not None:
                            return await _live_player_frame(3000)
                        return await _fr()

                    res = await video.watch(page, rate=rate, on_tick=_tick, frame=fr,
                                            resolve=_resolve_playback_frame,
                                            is_fin=_fin if live_popup is None else None,
                                            on_quiz=_vq_hook)
                    if live_popup is not None:
                        try:
                            await live_popup.close()
                        except Exception:
                            pass
                    msg, lv = _video_brief(tag, res)
                    ctx.log(msg, data=res, level=lv)
                    details.append({"chapter": node["txt"], "attach": tag, **res})
                    # 播放器确实跑起来过（哪怕没播完）就算「干过活」，值得等记账。
                    if float(res.get("played") or res.get("t") or 0) > 0:
                        did_work = True

                    if mod == "live":
                        if res.get("ok") and res.get("done"):
                            cst_live = await _catalog_settle(
                                ctx, page, course, node, rounds=8, gap=12, label=tag)
                            if ChapterCompletion.confirmed_by_catalog(cst_live):
                                did_work = True
                                ctx.log(f"{tag}：回放结束，目录确认直播任务点完成",
                                        level="info", code="live_replay_completed",
                                        data={"catalog": cst_live})
                                continue
                            stuck.add(ak)
                            ctx.log(f"{tag}：回放结束，但目录仍未确认完成",
                                    level="warn", code="live_catalog_pending",
                                    data={"catalog": cst_live})
                            continue
                        if not res.get("ok") and not await chaoxing.cards_alive(page):
                            ctx.log(f"{tag}：直播回放时任务点区域被清空，重开这一节",
                                    level="warn", code="cards_gone")
                            break

                    # 播到末尾 ≠ 平台认可。服务端按 playTime >= attDuration 判
                    # isPassed，而 playTime 是播放器**定时上报**的，最后一小段
                    # 常常根本没上报（实测 5.1：本地 ended 在 359s，服务端只有
                    # 300s/359s，差 59 秒）。
                    #
                    # 处理顺序（每一档都比「重播整段」便宜）：
                    #   1. 等二十来秒，让播放器最后一次上报落账；
                    #   2. 还没落账 → 从服务端记到的位置 seek 过去补那几十秒；
                    #   3. 之后交给收尾的 `_catalog_settle` 反复读目录 —— 算不算
                    #      完成只由目录页决定（mArg 的 isPassed 会长期停在 false）。
                    # 无论 1/2 成不成都不重播整段：整段重播既不会让服务端多记一秒，
                    # 又白烧 20 分钟（实测 6 节被这样重播，浪费 13 分钟）。
                    if res.get("ok") and res.get("done"):
                        if await _await_server_pass(ctx, page, a["idx"], tag,
                                                    a.get("server") or {}):
                            continue
                        stuck.add(ak)
                        if await _finish_tail(ctx, page, a["idx"], tag,
                                              a.get("server") or {}, rate, _fr, _fin):
                            ctx.log(f"{tag}：已补上末尾缺的那一段，等目录记账",
                                    level="info", code="tail_seek")
                        continue

                    if res.get("err") == "kicked":
                        kicks += 1
                        ctx.log(f"{node['txt']}：账号在别处登录，本页被踢回首页（第 {kicks} 次）—— "
                                f"等 {kick_wait}s 再重开（另一端口别同时登这个账号）",
                                level="warn", code="kicked",
                                data={"played": res.get("played"), "t": res.get("t"),
                                      "kicks": kicks})
                        if kick_limit and kicks >= kick_limit:
                            # 整个账号在别处活跃，继续开下一节只会互相踢。
                            raise KickedOut(
                                f"账号连续 {kicks} 次被学习通踢回首页（另一处正在登录这个号），"
                                f"这门课先让出去，过一会儿再来")
                        await asyncio.sleep(kick_wait)
                        if not await _open_again(node):
                            aborted = True
                            break
                        break

                    if not res.get("ok") and not await chaoxing.cards_alive(page):
                        # 内容被整块清空了：这一轮没意义，直接进入下一轮重开
                        ctx.log(f"{node['txt']}：任务点区域被平台清空了，重开这一节",
                                level="warn", code="cards_gone")
                        break

                elif mod == "link":
                    # 外链任务点：点一下就完成。实测 9.3.3 —— 点击前 fin=False，
                    # 2 秒后平台就挂上 ans-job-finished。以前它被归成 `other`
                    # 并被 `_pending_media` 排除，这类节永远刷不完。
                    # 分页遍历会销毁旧 iframe，切回后按本页索引重新定位。
                    clicked = await _click_current_link(page, a)
                    if not clicked.get("ok"):
                        ctx.log(f"{tag}：外链点不动（{clicked.get('err')}）",
                                level="warn", code="link_click_failed",
                                data={"click": clicked, "src": a.get("src")})
                        continue
                    ok = False
                    for _ in range(6):
                        await asyncio.sleep(2.0)
                        if await _fin():
                            ok = True
                            break
                    ctx.log(f"{tag}：外链{'已打开，平台已记为完成' if ok else '已点开，但平台还没记完成'}"
                            + ("" if ok else "（留待下一轮）"),
                            level="info" if ok else "warn", code="link_click",
                            data={"click": clicked, "src": a.get("src")})
                    if not ok:
                        stuck.add(ak)
                    else:
                        did_work = True
                elif mod == "pdf":
                    # 不复用探测分页时的旧 frame；每次只重取当前文档。
                    for attempt in range(2):
                        if attempt:
                            await asyncio.sleep(1)
                        if await _fin():
                            break
                        fr = await _fr()
                        if fr is None or fr.is_detached() or chaoxing.module_of(fr.url) != "pdf":
                            r = {"ok": False, "err": "当前页文档未加载"}
                        else:
                            r = await pdfmod.read_all(page, fr)
                        did_work |= bool(r.get("steps") or r.get("reach_end"))
                        confirmed = False
                        for _ in range(5 if r.get("ok") else 1):
                            await asyncio.sleep(1.5)
                            if await _fin():
                                confirmed = True
                                break
                        r.update(confirmed=confirmed, tab=want_tab, idx=a["idx"], attempt=attempt + 1)
                        details.append({"chapter": node["txt"], "attach": tag, "pdf": r})
                        outcome = "平台已确认" if confirmed else r.get("err", "已到末页，平台未确认")
                        ctx.log(f"{tag}：PDF 第{attempt + 1}次，{outcome}", data=r,
                                code="pdf_read", level="info" if confirmed else "warn")
                        if confirmed:
                            break
                elif mod in ("work", "exam"):
                    # 章节测验/作业交给 _chapter_test，这里不重复动
                    continue
                else:
                    ctx.log(f"{tag}：脚本不支持的任务点（{a.get('src') or mod}），"
                            f"这一项得手动完成", level="warn", code="attach_unsupported",
                            data={"src": a.get("src"), "module": mod})

            if aborted:
                break

            # 收尾核对：这一节真的完成了吗 —— 只认目录页。
            # 打开章节时目录 frame 已经被 cards 顶掉，直接读必然拿不到（日志里
            # 那串「目录仍有 ? 个待完成任务点」就是这么来的）。所以顺序是：
            # 先在当前页收集「还剩哪些任务点」（这要用 cards frame），再强制
            # 回课程目录页读一次权威状态。
            after = await chaoxing.marks(page)
            # 收尾这次只需要「还剩哪些任务点」，不必再等渲染（任务点刚才就在，
            # 只是可能被平台清空）。给 2 秒足够。
            # 但**先**看 cards 区域还在不在：被整块清空时等 2 秒纯属白等，
            # 而且会拿一份空列表去拼「剩 N 个」的日志，把原因说错。
            if await chaoxing.cards_alive(page):
                left_at = [x for x in await chaoxing.attach_frames(page, wait_s=2.0)
                           if not x["fin"]]
            else:
                left_at = []
            settle_rounds, settle_gap = _settle_budget(p)
            if did_work:
                cst2 = await _catalog_settle(ctx, page, course, node,
                                             rounds=settle_rounds, gap=settle_gap)
            else:
                # 这一轮什么都没替平台干（打开就看见空内容 / 任务点全是不支持的类型）。
                # 平台不会因为「我们看了它一眼」而记账 —— 实测 4.1 点开后原页面
                # 不动 24 秒，目录 6/12/18/24s 四次采样全是 pending 2/2。
                # 所以只读一次，不搭 96 秒的等待窗口。
                cst2 = await _catalog_once(page, course, node)
            if ChapterCompletion.confirmed_by_catalog(cst2):
                completion.record(node, page, {"done": True,
                                               "attaches": len(atts)})
                finished = True
                break
            # 一条日志说清「还剩什么」：以前是 cards 达标 + 目录待完成两条并排，
            # 读起来像在自相矛盾，其实只是两个数据源不同步。
            left_mods = ",".join(x["module"] for x in left_at) or "未知"
            pending = (cst2 or {}).get("pending", "?")
            ctx.log(f"{node['txt']}：还没做完 —— 剩 {len(left_at)} 个任务点（{left_mods}），"
                    f"目录标 {pending} 个未完成"
                    + ("；cards 说达标，是角标没刷新" if after.get("done") else ""),
                    level="warn", data={"left": [x["module"] for x in left_at],
                                         "catalog": cst2})
            left_note = (f"剩 {len(left_at)} 个任务点（{left_mods}），"
                         f"目录标 {pending} 个未完成")

        if has_test_tab and not finished and do_test:
            # 只有用户**勾了**「顺带做章节测验」才动这里。
            #
            # ⚠️ 以前这里没有 `do_test` 判断（当时注释还写「这一步与 do_test 无关」），
            # 于是只要这一节有「章节测验」分页就会切进去搜题作答 —— 用户明明没勾测验，
            # 却看到它在搜题、还用掉了号池额度。2026-12-11 用户投诉的「我明明没勾
            # 测验还是给我去搜题了」就是这条。
            ctx.log(f"{node['txt']}：切到「章节测验」分页", level="debug")
            test_frame = await chaoxing.open_chapter_test(page, node)
            if test_frame is None:
                ctx.log(f"{node['txt']}：切过去没等到答题页", level="warn",
                        code="chapter_test_missing")
            else:
                qinfo = await _quiz_from_frame(ctx, page, test_frame, node["txt"], details)
                # 交完卷要回到「1视频」分页，让 cards 换回 num=0 —— 否则后面的
                # 收尾核对看到的是 work 页，`.ans-attach-ct` 里没有视频。
                await chaoxing.switch_tab(page, 1, settle_ms=1500)
                # 只有**真的交了卷**才值得等平台记账（后台改分 + 重渲染角标）。
                #
                # 只存了草稿时目录不可能因为这次操作变绿 —— 等下去纯属白等，
                # 实测每节干耗 40 秒（3 节连续出现 39.8/39.9/40.0s），
                # 那正是「打开这一节要等很久」的观感来源。读一次就够。
                did = _quiz_submitted(qinfo)
                if did:
                    settle_rounds, settle_gap = _settle_budget(p)
                    cst_t = await _catalog_settle(ctx, page, course, node,
                                                  rounds=min(settle_rounds, 3),
                                                  gap=settle_gap)
                else:
                    cst_t = await _catalog_once(page, course, node)
                if ChapterCompletion.confirmed_by_catalog(cst_t):
                    completion.record(node, page, {"done": True, "attaches": len(atts)})
                    finished = True
                    ctx.log(f"{node['txt']}：章节测验交完，目录确认整节完成 ✓",
                            data={"catalog": cst_t})
                else:
                    # 措辞必须跟着「实际有没有交卷」走，否则会出现
                    # "只存草稿不交卷" 紧跟 "测验交了但…" 的自相矛盾。
                    pending = (cst_t or {}).get("pending", "?")
                    if did:
                        ctx.log(f"{node['txt']}：测验已交，目录还剩 {pending} 个任务点"
                                f"（多半是脚本做不了的那种，留着手动）",
                                data={"catalog": cst_t}, level="warn")
                        left_note = f"测验已交，目录仍剩 {pending} 个任务点"
                    else:
                        ctx.log(f"{node['txt']}：测验没交（{_quiz_not_submitted_reason(qinfo)}），"
                                f"目录还剩 {pending} 个任务点，这节留着", level="warn")
                        left_note = (f"测验没交（{_quiz_not_submitted_reason(qinfo)}），"
                                     f"目录仍剩 {pending} 个任务点")

        if do_test and not finished and not has_test_tab:
            if chaoxing.catalog_frame(page) is not None and not await chaoxing.cards_alive(page):
                # 前面视频收尾为了读目录状态，可能刚用 open_course(force=True) 退回了目录页；
                # 这里必须重进本节，否则 _chapter_test 找不到 cards 会误报「没有测验任务点」。
                await chaoxing.open_chapter(page, node)
            qinfo = await _chapter_test(ctx, page, node["txt"], details)
            # 测验完成后重新核对整节角标。同样分档：交了卷才等平台记账，
            # 没交卷（题库缺答案 → 只存草稿）读一次就够。
            settle_rounds, settle_gap = _settle_budget(p)
            if _quiz_submitted(qinfo):
                cst3 = await _catalog_settle(ctx, page, course, node,
                                             rounds=min(settle_rounds, 3),
                                             gap=settle_gap)
            else:
                cst3 = await _catalog_once(page, course, node)
            if ChapterCompletion.confirmed_by_catalog(cst3) and not finished:
                completion.record(node, page, {"done": True, "attaches": len(atts)})
                finished = True
                ctx.log(f"{node['txt']}：交完测验后目录确认整节完成 ✓",
                        data={"catalog": cst3})
            elif not finished and _quiz_submitted(qinfo) and any(
                    a["module"] in ("work", "exam") for a in atts):
                # 角标是 cards 页面里贴的 class，交卷后不一定就地刷新。重开一次这一节
                # 让平台重新算一遍任务点状态，再决定这一节到底算不算完成 ——
                # 否则交成功了也照样被记成未完成（9.1 就是这么被误判的）。
                # 没交卷时不重开：目录不会因为「重开」而变绿，纯属白等一轮（~19 秒）。
                if await _open_again(node):
                    again = await chaoxing.marks(page)
                    settle_rounds, settle_gap = _settle_budget(p)
                    cst4 = await _catalog_settle(ctx, page, course, node,
                                                 rounds=min(settle_rounds, 3),
                                                 gap=settle_gap)
                    ok4 = ChapterCompletion.confirmed_by_catalog(cst4)
                    if ok4:
                        completion.record(node, page, {"done": True, "attaches": len(atts)})
                        finished = True
                        ctx.log(f"{node['txt']}：交完测验重开核对，整节完成 ✓",
                                data={"catalog": cst4})
                    else:
                        # 措辞跟着"到底交没交"走，别再说"交完"。
                        why = ("已交卷" if _quiz_submitted(qinfo)
                               else f"没交卷（{_quiz_not_submitted_reason(qinfo)}）")
                        ctx.log(f"{node['txt']}：测验{why}，重开会话后目录仍未完成"
                                f"（剩 {again.get('task_text') or '?'}），这节留着",
                                data={"done": ok4, "catalog": cst4}, level="warn")

        chapter = {"index": idx, "chapter": node["txt"], "ok": finished}
        if skip_reason:
            chapter["skipped"] = skip_reason
        if finished:
            completed_so_far += 1
            kicks = 0        # 这一节能刷动，说明账号没在被别处占用，计数清零
            ctx.log(f"{node['txt']}：整节任务点已完成 ✓")
        else:
            # 剩下的全是脚本做不了的（zt/vote 投票、讨论之类）——重开一百遍
            # 也不会变绿。单独标记出来，既不要当成「我们的锅」反复重试，
            # 也别让它把整门课判成 failed。
            stuck = _unsupported_only(atts, do_test)
            if stuck:
                chapter["unsupported"] = [a.get("src") or a["module"] for a in stuck]
                chapter["left"] = "需手动完成"
            else:
                chapter["left"] = "未完成"
            # 具体原因另放 `note`。`left` 是面板与统计按值判断的短标签
            # （"未完成" / "需手动完成" / "打开失败"），不能把句子塞进去。
            if left_note:
                chapter["note"] = left_note
        chapters.append(chapter)

    chapters.sort(key=lambda chapter: chapter["index"])
    summary = _chapter_result_summary(chapters, completed_so_far, total)
    skipped = summary["skipped"]
    unsupported = summary["unsupported_chapters"]
    left = summary["left_chapters"]
    completed = summary["completed"]
    await completion.flush()
    ctx.progress({"course": course["name"], "index": total, "total": total,
                  "completed": completed, "percent": summary["percent"],
                  "chapter": "", "stage": "有未完成章节" if left else "完成"})
    if unsupported:
        ctx.log(f"有 {len(unsupported)} 节剩的是脚本做不了的任务点，需要手动点一下："
                f"{', '.join(chapter['chapter'] for chapter in unsupported[:5])}",
                level="warn", code="chapter_unsupported",
                data={"chapters": [c["chapter"] for c in unsupported],
                      "attaches": [c.get("unsupported") for c in unsupported]})
    if left:
        ctx.log(f"有 {len(left)} 节没做完：{', '.join(chapter['chapter'] for chapter in left[:8])}",
                level="warn", code="chapter_incomplete")
    ctx.log(f"全部走完：共 {total} 节，整节完成 {completed}（含跳过 {skipped}），"
            f"待手动 {len(unsupported)}，未完成 {len(left)}")
    return {"course": course["name"], "rate": rate, "chapters": chapters, "details": details,
            "total": total, "completed": completed, "skipped": skipped,
            "unsupported": summary["unsupported"], "left": summary["left"]}


async def _resolve_course(ctx: TaskCtx, page) -> dict[str, Any]:
    """优先用数据库里选好的课（course_id），否则按关键字现找。

    找不到**必须报错**：用 `courses[0]` 兜底时，用户勾的课被删/改名之后
    会悄悄刷另一门课，任务还显示 done。刷错课的代价比失败大得多。
    """
    from ..farm import scan

    cid = ctx.payload.get("course_id")
    want = str(ctx.payload.get("course") or "")
    if cid:
        row = scan.course_by_id(int(cid))
        if row and row.get("url"):
            ctx.log(f"课程取自数据库 #{cid}", level="debug")
            return {"name": row["name"], "url": row["url"],
                    "courseId": row["ext_id"], "clazzid": row["clazzid"],
                    "cpi": row["cpi"], "ext_id": row["ext_id"]}
        ctx.log(f"数据库里课程 #{cid} 没有可用 url，改按名字现找（{want or '未给名字'}）",
                level="warn", code="course_fallback")

    courses = await chaoxing.discover_courses(page)
    ctx.log(f"发现 {len(courses)} 门课", data={"first": [c["name"][:16] for c in courses[:5]]})
    if not courses:
        raise RuntimeError("课程列表为空（登录态可能已失效，重新跑一次 learners 扫描）")

    if not want:
        raise RuntimeError(
            "任务没带课程名，也没法从 course_id 定位到课程。"
            f"当前账号下发现 {len(courses)} 门课，请在界面上重新选课后再排任务")

    # 精确 > 包含，避免「高等数学」被「高等数学（下）」抢走
    for c in courses:
        if c["name"] == want:
            return c
    for c in courses:
        if want in c["name"] or c["name"] in want:
            return c

    names = "、".join(c["name"][:20] for c in courses[:8])
    raise RuntimeError(
        f"课程「{want}」不在当前账号的课程列表里（找到 {len(courses)} 门：{names}"
        f"{' 等' if len(courses) > 8 else ''}）。如果这门课已经结束或被隐藏，"
        "请重新扫描课程后重新选课")


async def _chapter_test(ctx: TaskCtx, page, chapter: str,
                        done: list[dict[str, Any]]) -> dict[str, Any]:
    """章节测验：读题 → 查题库 → 作答 → 交卷 → 记分 → 把正确答案回填题库。

    规则（有意为之）：
    - 题库**答不全就不交卷**。超星每门测验有重做次数上限（实测「剩余 3 次」），
      乱交一次就烧掉一次机会，还不如先把缺的题记下来。
    - `do_chapter_test` 只有在被用户勾选时才走这里；没勾就不碰测验。

    返回值就是这次的 `info`，调用方靠 `_quiz_submitted(info)` 决定日志措辞。
    """
    info: dict[str, Any] = {"chapter": chapter}
    try:
        items = await chaoxing.attaches(page)
        info["attaches"] = items
        quiz_atts = [x for x in items if x.get("kind") == "quiz"]
        info["has_quiz"] = bool(quiz_atts)
        info["quiz_done"] = bool(quiz_atts) and all(x.get("fin") for x in quiz_atts)
        info["quiz_title"] = ((quiz_atts[0].get("title") or quiz_atts[0].get("src", ""))[:40]
                              if quiz_atts else None)
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"{type(exc).__name__}: {exc}"
        done.append({"chapter": chapter, "quiz": info})
        return info

    if not info["has_quiz"]:
        ctx.log(f"{chapter}：没有测验任务点", data=info, level="debug")
        done.append({"chapter": chapter, "quiz": info})
        return info
    if info["quiz_done"]:
        # 交过 ≠ 分数够。任务点了「章节测验」时，顺手看一眼分数：
        # 低于 quiz_min_score（默认 60）且还有重做次数，就用题库重做一次刷分。
        min_score = float(ctx.payload.get("quiz_min_score", 60) or 0)
        if min_score <= 0:
            ctx.log(f"{chapter}：章节测验已完成，跳过", data=info, level="info")
            done.append({"chapter": chapter, "quiz": info})
            return info
        try:
            f0 = await quiz.open_quiz(page, timeout_ms=20_000)
            if f0 is not None and not quiz.is_result(f0):
                # 点开就是答题页（章节里那个 work iframe 还挂着，等于「重做」入口已经开好）
                ctx.log(f"{chapter}：章节测验已完成，但答题页可以进 —— 用题库重做一次",
                        level="warn")
                await _quiz_fill_submit(ctx, page, f0, chapter, qs_hint=None, info=info)
                done.append({"chapter": chapter, "quiz": info})
                return
            res0 = await quiz.read_result(f0) if f0 is not None else {}
            info["prev_score"] = res0.get("score")
            info["left"] = res0.get("left")
            if res0.get("error"):
                # 成绩页还没把自己画出来（frame 刚挂上 body 还是空的），读不到分数就不要再往下走：
                # 盲重做会白烧一次重做次数，而且拿不到「现在几分」这个前提。
                ctx.log(f"{chapter}：成绩页没读到分数（{res0['error']}），这次不刷分", level="warn")
                done.append({"chapter": chapter, "quiz": info})
                return
            score0 = float(res0.get("score") or 0)
            left0 = int(res0.get("left") or 0)
            if not res0 or res0.get("score") is None or score0 >= min_score or left0 <= 0:
                ctx.log(f"{chapter}：章节测验已完成（{info['prev_score']} 分，重做 {info['left']} 次），"
                        f"不需要刷分", data={"score": info["prev_score"], "left": info["left"]},
                        level="info")
                done.append({"chapter": chapter, "quiz": info})
                return
            ctx.log(f"{chapter}：测验只有 {info['prev_score']} 分（要 ≥{min_score:g}），"
                    f"用题库重做一次", data={"score": info["prev_score"], "left": left0}, level="warn")
            frame = await quiz.redo(page, timeout_ms=25_000)
            if frame is None:
                ctx.log(f"{chapter}：点不到「重做」，放弃刷分", level="warn")
                done.append({"chapter": chapter, "quiz": info})
                return
            await _quiz_fill_submit(ctx, page, frame, chapter, qs_hint=None, info=info)
        except Exception as exc:  # noqa: BLE001
            info["error"] = f"{type(exc).__name__}: {exc}"
            ctx.log(f"{chapter}：刷分失败 {info['error']}", level="warn")
        done.append({"chapter": chapter, "quiz": info})
        return info

    try:
        frame = await quiz.open_quiz(page, timeout_ms=20_000)
        if frame is None:
            ctx.log(f"{chapter}：点开测验后没找到答题页，跳过", level="warn", data=info)
            done.append({"chapter": chapter, "quiz": info})
            return info
        if quiz.is_result(frame):
            # 点开就是成绩页 = 之前已经交过。成绩页可能公开正确答案（看老师设置），
            # 公开就抄进题库，然后借「重做」把这一节刷成满分；不公开就只记录。
            res = await quiz.read_result(frame)
            info["prev_score"] = res.get("score")
            info["left"] = res.get("left")
            visible = [it for it in (res.get("items") or []) if it.get("right")]
            learned = qbank.learn_from_items(visible, source=f"result:{chapter}")
            info["learned"] = learned
            info["answers_visible"] = bool(visible)
            ctx.log(f"{chapter}：测验之前已交过（{res.get('score')} 分，可重做 {res.get('left')} 次）；"
                    f"成绩页{'公开答案，抄回 ' + str(learned) + ' 题' if visible else '不公开正确答案'}"
                    f"（题库共 {qbank.stats()['count']} 题）",
                    data={k: info[k] for k in ("prev_score", "left", "learned", "answers_visible")},
                    level="info")
            if not res.get("left") or int(res.get("left") or 0) <= 0:
                done.append({"chapter": chapter, "quiz": info})
                return
            frame = await quiz.redo(page, timeout_ms=25_000)
            if frame is None:
                ctx.log(f"{chapter}：点不到「重做」，停在成绩页", level="warn")
                done.append({"chapter": chapter, "quiz": info})
                return
        qs = await quiz.questions(frame)
        info["qcount"] = len(qs)
        info["kinds"] = {quiz.QTYPE_NAME.get(q.qtype, str(q.qtype)): 0 for q in qs}
        for q in qs:
            k = quiz.QTYPE_NAME.get(q.qtype, str(q.qtype))
            info["kinds"][k] += 1
        if not qs:
            ctx.log(f"{chapter}：答题页一题都没读到", level="warn", data=info)
            done.append({"chapter": chapter, "quiz": info})
            return info

        answers = {i: qbank.get(q.stem, q.qtype, q.options)
                   for i, q in enumerate(qs, 1)}
        known = {i: a for i, a in answers.items() if a}
        missing = [i for i, a in answers.items() if not a]
        if missing and not ctx.payload.get("bank_only"):
            known, missing = await _answer_via_api(ctx, frame, qs, known, missing, chapter, info)
        filled = await quiz.fill_all(frame, qs, quiz.plan_from_letters(qs, known))
        info["filled"] = sum(1 for x in filled if x.get("ok"))   # skipped = 草稿里已是这个值，也算已填
        info["known"] = len(known)
        info["missing"] = missing[:20]

        if missing:
            ctx.log(f"{chapter}：测验 {len(qs)} 题，题库只有 {len(known)} 题有答案、"
                    f"缺 {len(missing)} 题（题号 {missing[:8]}）",
                    data=info, level="debug")
            probed = False
            if ctx.payload.get("quiz_probe_first"):
                # 缺答案时的兜底：先试交一次拿成绩页的正确答案，再重做交满分。
                # 代价是消耗**一次重做机会**，所以交之前必须先问清楚：这张卷子
                # 交完之后还剩不剩重做。只剩一次 / 页面写明只能交一次的，
                # 试交就等于把卷子锁死在低分上 —— 那种情况一律只存草稿。
                att: dict[str, Any] = {}
                probe_frame = await quiz.find_work_frame(page)
                if probe_frame is None:
                    ok, why = False, "找不到答题页，无法确认剩余次数"
                else:
                    att = await quiz.attempt_left(probe_frame)
                    ok, why = _probe_allowed(att)
                if ok:
                    ctx.log(f"{chapter}：缺答案，允许试交（{why}）",
                            data={"attempt": att}, level="debug")
                    info.update(await _quiz_probe_round(ctx, page, chapter, qs, info))
                    probed = True
                else:
                    info["probe_skipped"] = why
                    ctx.log(f"{chapter}：缺 {len(missing)} 题答案，但{why}，"
                            f"只存草稿不试交（试交至少需要 2 次提交机会）",
                            level="debug", code="probe_blocked_no_retry",
                            data={"attempt": att})
            if not probed:
                # 存草稿只在"确定不交"时做：试交前先存一次草稿会把页面状态推走
                # （保存后有些题型会重新渲染），紧接着再提交容易拿不到答案。
                await quiz.save(frame)
                ctx.log(f"{chapter}：已存草稿，不交卷（缺 {len(missing)} 题答案）",
                        data={"missing": missing[:20]}, level="debug")
            done.append({"chapter": chapter, "quiz": info})
            return info

        await _quiz_do_submit(ctx, frame, page, chapter, qs, info)
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"{type(exc).__name__}: {exc}"
        ctx.log(f"{chapter}：章节测验出错 {info['error']}", level="warn", data=info)
    done.append({"chapter": chapter, "quiz": info})
    return info


async def _answer_via_api(ctx: TaskCtx, frame, qs: list[Any],
                          known: dict[int, str], missing: list[int],
                          chapter: str, info: dict[str, Any]) -> tuple[dict[int, str], list[int]]:
    """题库缺的题去问插件自己的 AI 解题接口（`/dxai/submit/exercise/solve`，走号池换号）。

    这条链路是拆插件拆出来的真答案入口：插件 `SolveExercise` → 后台 → www 上的
    接口。每个号每天有额度，打光回 errNo=4002（**别用 userinfo 的 energy 判断**，
    那是占位值，见 pool/quota.py 的模块注释），answer.solve_questions 会自动
    换号；号池空了就返回手里已有的答案，剩下的题算缺。
    """
    picked = [qs[i - 1] for i in missing]
    course = None
    try:
        cid = ctx.payload.get("course_id")
        course = scan.course_by_id(int(cid)) if cid else None
    except Exception:  # noqa: BLE001 课程信息只是给接口的提示，取不到不影响答题
        course = None
    ctx.log(f"{chapter}：题库缺 {len(missing)} 题，改用搜题酱接口（号池）作答", level="debug")

    notes: list[str] = []
    # 进度条用的上下文：题目总数 + 已经问到第几题。
    # 2026-12-11 用户要求「在任务里面要显示正在答题而不是一直打开章节」——
    # 以前整段答题期间 stage 一直停在「打开章节」，看不出在干什么。
    total_q = len(qs)
    state = {"asked": 0, "got": 0}

    def _progress() -> None:
        ctx.progress({"chapter": chapter,
                      "index": state["asked"], "total": total_q,
                      "percent": int(state["asked"] * 100 / max(1, total_q)),
                      "stage": f"答题 {state['asked']}/{total_q}",
                      "answered": state["got"]})

    def on_log(msg: str) -> None:
        """逐题实时输出 + 同步推进进度条。

        以前是把 30 条压成一行「AI 逐题 30 条（最后 3 条）」，用户完全看不出
        每题答了什么 —— 2026-12-11 用户要求「答题的时候要简洁的显示每一题」。
        现在每题一条，格式统一成 `<题号> <题型> → <答案>`，来源是
        `answer.solve_questions` 里 `say()` 发出的原文（已经是这个形状）。

        `notes` 仍然留着：`info["api"]` 要用它做排查数据。
        """
        notes.append(str(msg))
        state["asked"] += 1
        # `say()` 里有「→」的才是真拿到了答案（失败/换号那些没有）
        if "→" in str(msg):
            state["got"] += 1
        ctx.log(f"{chapter}：{msg}", level="info", code="solve")
        # stage 里带上了「答题 N/M」，`progress()` 判「stage 变了」就会立刻落库，
        # 面板每秒刷新一次就能看到数字在走。
        _progress()

    def _flush_notes() -> None:
        """面板正文已经逐条打过了，这里不再重复打一行汇总。"""
        return

    # 先把 stage 切到「答题 0/N」再开始问。否则整段答题期间面板一直显示
    # 上一阶段的「打开章节」，用户看不出在干什么（2026-12-11 反馈）。
    _progress()

    try:
        got = await answer.solve_questions(
            frame, list(qs),
            course_name=(course or {}).get("name") or ctx.payload.get("course") or "",
            course_ext=str((course or {}).get("ext_id") or ""),
            chapter=chapter, out=info, known=dict(known), on_log=on_log)
    except NoAvailableAccount as exc:
        info["api"] = {"ok": False, "why": str(exc)}
        info["skipped_by_pool"] = True
        _flush_notes()
        # 开场已经有一条全局的「额度已用尽」警告了，这里只留过程记录，
        # 免得每章都再刷一遍同样的黄字。
        ctx.log(f"{chapter}：题库缺的 {len(missing)} 题没处问（{exc}），这节只存草稿",
                level="debug", code="pool_exhausted")
        return known, missing
    except Exception as exc:  # noqa: BLE001
        info["api"] = {"ok": False, "why": f"{type(exc).__name__}: {exc}"}
        _flush_notes()
        ctx.log(f"{chapter}：AI 解题失败 {info['api']['why']}，这 {len(missing)} 题留空", level="warn")
        return known, missing

    answered = {i: a for i, a in got.items() if a and i not in known}
    known.update(answered)
    still = [i for i in missing if i not in known]
    info["api"] = {"asked": len(picked), "got": len(answered), "still": still[:20]}
    _flush_notes()
    # 只在"一题都没答出来"时报警：答出来几题后面那句「还缺 N 题」会说，
    # 两条并列只会让面板看起来在自我矛盾。
    ctx.log(f"{chapter}：接口补答 {len(answered)} 题（还缺 {len(still)}）",
            data=info["api"], level="debug" if answered else "warn")
    return known, still


async def _quiz_do_submit(ctx: TaskCtx, frame, page, chapter: str,
                          qs: list[Any], info: dict[str, Any]) -> None:
    """交卷 + 读分 + 把这次学到的正确答案回填题库。"""
    res = await quiz.submit(frame, page)
    info["submit"] = {"ok": res.get("ok"),
                      "server": (res.get("server") or {}).get("body", "")[:120]}
    info["score"] = res.get("score")
    info["times"] = res.get("times")
    info["left"] = res.get("left")
    learned = qbank.learn_from_result(res.get("items") or [], qs,
                                      source=f"task{ctx.task_id or 0}:{chapter}")
    info["learned"] = learned
    # 成绩页题干是明文 → 和这次解码出来的题干对齐，学字体错字纠正表。
    dec = info.get("stems_dec") or []
    plain = [str(it.get("stem") or "") for it in (res.get("items") or [])]
    if dec and plain and len(dec) == len(plain):
        added = cxfix.learn(list(zip(dec, plain)))
        info["fix"] = len(added)
        if added:
            ctx.log(f"{chapter}：字体纠正表新增 {len(added)} 条（{'、'.join(list(added)[:6])}）",
                    level="info")
    ctx.log(f"{chapter}：测验已交卷，得分 {res.get('score')}，回填题库 {learned} 题"
            f"（题库共 {qbank.stats()['count']} 题）",
            data={"score": info["score"], "learned": learned, "left": info["left"],
                  "submit_ok": info["submit"]["ok"]},
            level="info" if res.get("ok") else "warn")


async def _quiz_from_frame(ctx: TaskCtx, page, frame, chapter: str,
                           done: list[dict[str, Any]]) -> dict[str, Any]:
    """在一个**已经拿到的**答题 frame 上作答并交卷。

    与 `_chapter_test` 的区别是入口不同：这里 frame 来自
    `chaoxing.open_chapter_test()`（点 `2章节测验` 分页拿到的 doHomeWorkNew），
    不依赖 `.ans-attach-ct` 里能不能看见 work 任务点。

    提交策略不一样：章节测验是**任务点**，不交这一节就永远挂着
    「1 个待完成任务点」，目录永远不绿。所以题库/AI 答不全时交给
    「缺答案先试交」开关（payload.quiz_probe_first）决定：
      - 勾了：先猜着交一次 → 从成绩页抄回正确答案 → 重做交满分
      - 没勾：只存草稿，这节留着等答案
    """
    info: dict[str, Any] = {"chapter": chapter, "from": "chapter_tab"}
    try:
        if quiz.is_result(frame):
            res = await quiz.read_result(frame)
            info["prev_score"] = res.get("score")
            info["left"] = res.get("left")
            info["already"] = True
            ctx.log(f"{chapter}：测验已经交过（{res.get('score')} 分），不再动它",
                    data={"score": info["prev_score"], "left": info["left"]}, level="info")
            done.append({"chapter": chapter, "quiz": info})
            return info

        qs = await quiz.questions(frame)
        info["qcount"] = len(qs)
        if not qs:
            ctx.log(f"{chapter}：章节测验一题都没读到", level="warn", data=info)
            done.append({"chapter": chapter, "quiz": info})
            return info

        answers = {i: qbank.get(q.stem, q.qtype, q.options)
                   for i, q in enumerate(qs, 1)}
        known = {i: a for i, a in answers.items() if a}
        missing = [i for i, a in answers.items() if not a]
        if missing and not ctx.payload.get("bank_only"):
            known, missing = await _answer_via_api(ctx, frame, qs, known, missing, chapter, info)
        # 缺答案怎么处理，只看「缺答案先试交」这一个开关（payload.quiz_probe_first）：
        #   勾了 → 猜着交一次换回正确答案，再重做交满分（_quiz_probe_round 里自带猜）
        #   没勾 → 存草稿不交，这一节留着等答案
        # 猜答案不是独立行为，它就是试交的第一步：不试交就不存在"猜"，所以不另设开关。
        if missing:
            if not ctx.payload.get("quiz_probe_first"):
                # 用户看到的那条 warn 由调用方按「到底交没交」统一打，
                # 这里只留过程明细，免得同一件事黄两次。
                ctx.log(f"{chapter}：缺 {len(missing)} 题答案，未勾「缺答案先试交」→ 存草稿不交卷",
                        data={"missing": missing[:20]},
                        level="debug", code="probe_off")
                await quiz.save(frame)
                info["skipped_submit"] = "probe_off"
                done.append({"chapter": chapter, "quiz": info})
                return info
            probe_frame = frame if frame is not None else await quiz.find_work_frame(page)
            att = await quiz.attempt_left(probe_frame) if probe_frame is not None else {}
            ok_probe, why = _probe_allowed(att)
            if not ok_probe:
                info["probe_skipped"] = why
                ctx.log(f"{chapter}：缺 {len(missing)} 题答案，但{why}，只存草稿不试交",
                        level="debug", code="probe_blocked_no_retry", data={"attempt": att})
                await quiz.save(frame)
                done.append({"chapter": chapter, "quiz": info})
                return info
            ctx.log(f"{chapter}：缺 {len(missing)} 题答案，允许试交（{why}）",
                    data={"attempt": att}, level="debug")
            info.update(await _quiz_probe_round(ctx, page, chapter, qs, info))
            done.append({"chapter": chapter, "quiz": info})
            return info
        await quiz.fill_all(frame, qs, quiz.plan_from_letters(qs, known))
        info["known"] = len(known)
        info["missing"] = missing[:20]
        await _quiz_do_submit(ctx, frame, page, chapter, qs, info)
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"{type(exc).__name__}: {exc}"
        ctx.log(f"{chapter}：章节测验出错 {info['error']}", level="warn", data=info)
    done.append({"chapter": chapter, "quiz": info})
    return info


async def _quiz_fill_submit(ctx: TaskCtx, page, frame, chapter: str,
                            qs_hint: list[Any] | None, info: dict[str, Any]) -> None:
    """重做后的第二次作答：读题 → 查题库 → 答全才交。"""
    qs = qs_hint or await quiz.questions(frame)
    info["qcount"] = len(qs)
    if not qs:
        ctx.log(f"{chapter}：重做后的答题页一题都没读到", level="warn", data=info)
        return
    answers = {i: qbank.get(q.stem, q.qtype, q.options)
                   for i, q in enumerate(qs, 1)}
    known = {i: a for i, a in answers.items() if a}
    missing = [i for i, a in answers.items() if not a]
    if missing and not ctx.payload.get("bank_only"):
        known, missing = await _answer_via_api(ctx, frame, qs, known, missing, chapter, info)
    filled = await quiz.fill_all(frame, qs, quiz.plan_from_letters(qs, known))
    info["redo_filled"] = sum(1 for x in filled if x.get("ok") and not x.get("skipped"))
    # 重做是为了交满分：答案没抄全就停在草稿，不猜 —— 试交这一轮的收获就是正确答案，
    # 猜着交第二次等于把「重做」这条唯一机会浪费掉。
    if missing:
        await quiz.save(frame)
        ctx.log(f"{chapter}：重做时题库还缺 {len(missing)} 题（{missing[:8]}），不交卷",
                data={"missing": missing[:20]}, level="warn")
        return
    await _quiz_do_submit(ctx, frame, page, chapter, qs, info)


async def _click_current_link(page, att):
    """只操作当前分页的外链；加载中或再次换帧时短暂重试。"""
    result = {"ok": False, "err": "当前分页的外链尚未加载"}
    for attempt in range(4):
        if attempt:
            await asyncio.sleep(0.5)
        frame = await chaoxing.attach_frame_at(page, att["idx"])
        if frame is None or frame.is_detached() or chaoxing.module_of(frame.url) != "link":
            continue
        result = await chaoxing.click_hyperlink({**att, "frame": frame})
        if result.get("ok"):
            break
    return result


def _pending_media(atts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """这一节里「还能在任务点循环里干活」的项：视频/直播/PDF/音频等。

    work（章节测验）和 exam（考试）必须排除掉，它们由 `_chapter_test` 单独处理。
    不排除的话，循环体里对 work 只会 `continue`，于是：
      `todo` 永远非空 → 循环末尾的「还没做完」永远成立 → `finished` 永远 False
      → 每节都白白重开 `chapter_retry+1` 轮，最后还被记成未完成。

    `other` 也要排除：这类任务点（`ananas/modules/zt/vote/index-pc-new.html`
    的作品投票、讨论等）脚本做不了，放进 todo 只会每轮重试时打一句
    「未知任务点类型」，并不能让它变成已完成。它们的收尾判定见
    `_unsupported_only()`。
    """
    return [a for a in atts
            if a.get("module") not in ("work", "exam", "other") and not a.get("fin")]


def _unsupported_only(atts: list[dict[str, Any]], do_test: bool) -> list[dict[str, Any]]:
    """还没完成、且脚本真的做不了的任务点（zt/vote 投票、没勾测验时的作业）。

    只有「剩下的全部是这类」时才返回非空 —— 只要还有一个视频/PDF 没做完，
    就说明这一节还能靠脚本推进，不该被当成不可完成。

    ⚠️ 白名单必须与 `_brush_on_page` 任务点循环的分支一一对应：
    循环实现 `video`/`live`、`link`（外链，点一下即完成）、`pdf`（滚到底）、
    `work`/`exam`（交给 `_chapter_test`），其余一律走 `else` 打
    `attach_unsupported`（如 `zt/vote` 投票、`zt/topicAttachment` 知识图谱）。
    以前这里多写了 `document`/`audio`，于是「只剩 audio/document 的一节」
    拿不到 unsupported 标记，被记成 `left="未完成"`，整门课永远 failed、
    按 30/60/120 无限重刷。改循环新增分支时，这里必须同步。
    """
    left = [a for a in atts if not a.get("fin")]
    if not left:
        return []
    if any(a["module"] in _MEDIA_MODULES for a in left):
        return []
    if do_test and any(a["module"] in ("work", "exam") for a in left):
        return []
    return left


# 任务点循环真正实现了的「媒体类」模块：见 `_brush_on_page` 的
# `if mod in ("video", "live")` / `elif mod == "pdf"` 两个分支。
_MEDIA_MODULES = ("video", "live", "pdf", "link")


# ---------------------------------------------------------------- 视频补尾
#
# 为什么需要「补尾」这一层
# ------------------------
# 服务端按 `playTime >= attDuration` 判 `isPassed`，而 `playTime` 是播放器
# **定时上报**的。实测最后一小段（20~30 秒）常常还没落账，于是本地已经播到
# `dur-4s` 了，服务端 `isPassed` 还是 false、目录还是「1 个待完成」。
#
# 老代码在这种情况下做的是「重开这一节，整段重播一遍」—— 20 分钟的视频白跑，
# 而且跑完仍然只差那 30 秒，于是再重播。任务 92 里 6 节被这样重播，白白多花
# 13 分钟，最后 46 节全部记成「未完成」。
#
# 正确的做法有两条，都很便宜：
#   1. 先等几秒，让播放器的最后一次上报落账（`_await_server_pass`）；
#   2. 还没落账就 `seek` 到服务端自己记到的位置往后再补 —— 从 19:24 跳到
#      19:26 而不是从 0 开始（`_finish_tail`）。


def _resume_from(srv: dict[str, Any] | None) -> float | None:
    """服务端记到的播放位置（秒）。读不到可信值时返回 None。

    单位：`CARDS_PASSED_JS` 已经把上游的毫秒换算成秒再返回（`playTime: p`，
    其中 `p = Number(x.playTime)/1000`），所以这里直接就是秒。实测日志里
    `服务端已记 1142s/1169s` 与 mArg 的 `playTime` 一比一，可以印证。
    """
    if not isinstance(srv, dict):
        return None
    try:
        played = float(srv.get("playTime") or 0)
    except (TypeError, ValueError):
        return None
    if played <= 0:
        return None
    dur = float(srv.get("attDuration") or 0)
    if dur > 0 and played > dur:          # 数据自相矛盾时按总时长封顶
        played = dur
    return max(0.0, played - 3.0)      # 回退 3 秒做衔接，避免从秒边界硬切


async def _await_server_pass(ctx: TaskCtx, page, idx: int, tag: str,
                             srv: dict[str, Any] | None,
                             rounds: int = 4, gap: float = 5.0) -> bool:
    """本地已到末尾、mArg 还没认 —— 先给它几次上报的机会。

    注意：`mArg.attachments[i].isPassed` **会滞后**，而且有时永远不转 true
    （实测 5.1 人格定义：mArg 一直是 isPassed:false，但目录页 2 秒后就绿了）。
    所以这里只用来「早退」——真正算不算完成由目录页决定，见 `_catalog_settle`。
    """
    for _ in range(max(0, rounds)):
        await asyncio.sleep(gap)
        now = await chaoxing.attach_passed(page, idx)
        if now and now.get("isPassed"):
            ctx.log(f"{tag}：服务端已补记通过"
                    f"（{now.get('playTime')}s/{now.get('attDuration')}s）",
                    data={"server": now, "before": srv}, level="info")
            return True
        srv = now or srv
    return False


async def _catalog_settle(ctx: TaskCtx, page, course, node: dict[str, Any],
                          rounds: int = 8, gap: float = 12.0,
                          label: str = "") -> dict[str, Any] | None:
    """回目录页反复读，直到这节在目录里变成「无待完成任务点」。

    为什么要循环：目录由服务端渲染，而服务端的 `playTime` 记账比播放器本地
    落后很多。实测三例：
      * 5.1 人格定义：视频 09:59:01 到末尾、09:59:13 补尾 → 10:00:29 目录才绿（差 88s）
      * 7.7 负向投射：10:18:14 补尾完成 → 10:19:15 仍 pending（差 61s，刚好超预算）
      * 6.4 情绪健康：10:11:52 补偿失败 → 10:11:54 目录已经绿了
    只读一次目录（原来就是这么写的）几乎必然读到「还差 1 个」，然后重开整节 ——
    那一节 20 分钟的视频就这样白播一遍。默认 8×12=96 秒，比整段重播便宜得多。

    ⚠️ 顺序是「先读、后睡」。以前的写法是进循环先 `sleep(gap)` 再读，于是
    「首次读到未绿」之后必然白睡满 12 秒才可能看到第二次 —— 而目录角标常常
    在 2 秒内就刷好了。实测 10.6 那节：交卷到「目录确认整节完成」只用了 3.5 秒，
    但等待窗口仍按 12 秒算。
    """
    cid = str(node.get("chapter_id") or "")
    tag = label or node.get("txt") or ""
    budget = max(0, int(rounds))
    for i in range(budget + 1):
        cst = await chaoxing.chapter_state(page, cid)
        if cst is None:
            # 打开章节后目录 frame 常被 cards 顶掉，回课程页读一次权威状态。
            await chaoxing.open_course(page, course, force=True)
            cst = await chaoxing.chapter_state(page, cid)
        ok = ChapterCompletion.confirmed_by_catalog(cst)
        if ok:
            if i:
                ctx.log(f"{tag}：等平台记账后目录已确认完成",
                        data={"catalog": cst, "rounds": i},
                        level="info", code="catalog_late")
            return cst
        if i >= budget:
            return cst
        await asyncio.sleep(gap)
    return None


async def _catalog_once(page, course, node: dict[str, Any]
                        ) -> dict[str, Any] | None:
    """只读一次目录（不等待）。

    用在「目录不可能因为刚才那一步而变化」的场合 —— 最典型的是章节测验
    **只存了草稿没交卷**：平台不会因为我们保存草稿就改角标，等下去是纯白等。
    实测这种等待每节 40 秒、连续 3 节 120 秒，正是「打开这节要等很久」的来源。
    """
    cid = str(node.get("chapter_id") or "")
    cst = await chaoxing.chapter_state(page, cid)
    if cst is None:
        await chaoxing.open_course(page, course, force=True)
        cst = await chaoxing.chapter_state(page, cid)
    return cst


def _settle_budget(payload: dict[str, Any]) -> tuple[int, float]:
    """目录记账等待预算，可由任务 payload 覆盖（测试与调试用）。

    `catalog_settle_rounds: 0` 就等于退回「只读一次目录」的老行为。
    """
    try:
        rounds = int(payload.get("catalog_settle_rounds", 8))
    except (TypeError, ValueError):
        rounds = 8
    try:
        gap = float(payload.get("catalog_settle_gap", 12.0))
    except (TypeError, ValueError):
        gap = 12.0
    return max(0, rounds), max(0.0, gap)


async def _finish_tail(ctx: TaskCtx, page, idx: int, tag: str,
                       srv: dict[str, Any] | None, rate: float,
                       resolve, is_fin) -> bool:
    """跳到服务端记到的位置，只补最后那一段缺口。补完了就返回 True。

    ⚠️ 这里的返回值是「**补尾这一动作做完了**」，不是「服务端已认可」。
    服务端的 `mArg.attachments[i].isPassed` 会长期停在 false（实测 5.1 人格定义
    播完之后一直是 false），而目录页 2 秒后就绿了 —— 用 mArg 判成败会把成功的
    补尾报成失败。算不算完成只由收尾的 `_catalog_settle` / 目录页决定。

    为什么要补尾而不是重播整段：服务端 `playTime` 记的是「真正被上报的秒数」。
    实测 5.1：本地 `ended` 在 359s，服务端只有 300s/359s —— 差 59 秒没上报。
    这时从 297s 补到末尾只要 1 分钟，整段重播要 6 分钟，还未必补得上。
    """
    at = _resume_from(srv)
    if at is None:
        return False
    # ⚠️ 必须先**重新问一次**服务端。调用方传进来的 `srv` 是 `attach_frames()`
    # 在开播之前拍的快照，可能落后十几分钟 —— 实测 8.9 那节：快照写
    # `240s/999s`，而本地刚刚才播到 999s 的末尾，按快照补尾等于把 12 分钟
    # 再放一遍。刷新之后若已经 `isPassed`，根本不用补。
    fresh = await chaoxing.attach_passed(page, idx)
    if fresh is not None:
        if fresh.get("isPassed"):
            ctx.log(f"{tag}：服务端已确认通过"
                    f"（{fresh.get('playTime')}s/{fresh.get('attDuration')}s），无需补尾",
                    data={"server": fresh}, level="info")
            return True
        srv = fresh
        at = _resume_from(srv)
        if at is None:
            return False
    dur_srv = float((srv or {}).get("attDuration") or 0)
    if dur_srv and dur_srv - at <= 2:
        return True                    # 服务端其实已经记满了，不需要补
    # resolve() 内部会碰 Playwright locator，而 locator 默认无限等待 ——
    # frame 已失效时它会永久挂住（实测 2026-12-10 卡死 15 分钟）。
    # 这里外面再兜一层硬超时，保证最坏情况也只是「补尾失败」，不会拖死整个任务。
    try:
        fr = await asyncio.wait_for(resolve(), timeout=25)
    except Exception:  # noqa: BLE001  超时 / frame 失效
        ctx.log(f"{tag}：补尾时重新解析 frame 失败（超时或已失效），跳过补尾",
                level="warn", code="tail_resolve_failed")
        return False
    if fr is None:
        return False
    seek = await video.seek_to(fr, at)
    if not seek.get("ok"):
        ctx.log(f"{tag}：补尾时 seek 失败（{seek.get('err')}）", level="warn",
                code="tail_seek_failed", data={"seek": seek, "server": srv})
        return False
    dur = float(seek.get("dur") or 0)
    left = max(1.0, dur - at) if dur else 0.0
    ctx.log(f"{tag}：本地已到末尾，服务端记 {srv.get('playTime') if srv else '?'}s/"
            f"{srv.get('attDuration') if srv else '?'}s —— 从 {round(at)}s 补最后 "
            f"{round(left)}s", data={"seek": seek, "server": srv}, level="info",
            code="tail_seek")
    # 补尾通常只有几十秒，但服务端落后很多时可能要跑十几分钟（实测
    # 1322s/3185s，要补 1867 秒）。这段时间**必须有心跳**，否则用户看到的是
    # 「任务卡住了、一点日志都没有」。这里给一个低频 tick，30 秒打一条。
    _tail_last = {"ts": 0.0}

    def _tail_tick(st, _t=tag, _total=left):
        import time as _time
        now_ = _time.monotonic()
        if now_ - _tail_last["ts"] < 30:
            return
        _tail_last["ts"] = now_
        t = float(st.get("t") or 0)
        ctx.progress({"chapter": _t, "percent": 0,
                      "t": round(t), "dur": round(float(st.get("dur") or 0)),
                      "stage": "补尾中"})
        ctx.log(f"{_t}：补尾中 {_mmss(t)}/{_mmss(st.get('dur'))}"
                f"（还差约 {_mmss(max(0, _total - (t - at)))}）",
                level="debug", code="tail_progress")

    res = await video.watch(page, rate=rate, frame=fr, resolve=resolve, is_fin=is_fin,
                            seconds=min(1800.0, left / max(1.0, rate) + 120.0),
                            remain_ok=1.0, on_tick=_tail_tick)
    if res.get("done"):
        return True
    ctx.log(f"{tag}：补尾没跑完（{res.get('err') or '末尾未到'}）", level="warn",
            code="tail_incomplete", data=res)
    return False


def _mmss(sec: Any) -> str:
    """秒 → `1:23`；拿不到值就 `?`。日志里不要出现裸浮点。"""
    try:
        s = int(round(float(sec)))
    except (TypeError, ValueError):
        return "?"
    if s < 0:
        return "?"
    return f"{s // 60}:{s % 60:02d}"


def _video_brief(tag: str, res: dict[str, Any]) -> tuple[str, str]:
    """视频任务的日志文案 + 级别。别再把整个 dict 塞进 message。

    措辞必须区分「播到末尾」和「服务端认可」—— 以前两者都写成「视频播完」，
    紧接着下一行就是「还没做完 —— 剩 1 个任务点（video）」，读日志的人只会
    以为程序在自相矛盾。真相是本地播完了、服务端没记账。
    """
    played = _mmss(res.get("played"))
    if res.get("ok") and res.get("done"):
        tail = ("末帧 ended" if res.get("ended") else "距末尾 1 秒内")
        return (f"{tag}：播到末尾（{_mmss(res.get('t'))}/{_mmss(res.get('dur'))}，"
                f"{tail}，本轮 {played}）", "info")
    if res.get("ok"):
        return f"{tag}：视频没到末尾（停在 {_mmss(res.get('t'))}，本轮 {played}）", "warn"
    return f"{tag}：视频没播完 —— {res.get('err') or '未知原因'}（本轮 {played}）", "warn"


def _quiz_submitted(info: dict[str, Any] | None) -> bool:
    """这次到底有没有把卷子交上去 —— 日志措辞只认这个，不认"走完了流程"。"""
    if not info:
        return False
    if info.get("skipped_submit") or info.get("probe_skipped"):
        return False
    if info.get("error"):
        return False
    if info.get("already"):
        return True          # 之前就交过，目录不绿也不是这次的锅
    if info.get("submit"):
        return bool(info["submit"].get("ok"))
    return False


def _quiz_not_submitted_reason(info: dict[str, Any] | None) -> str:
    """一句话说清楚"为什么没交"，给日志用。"""
    info = info or {}
    if info.get("probe_skipped"):
        return str(info["probe_skipped"])
    if info.get("skipped_submit") == "probe_off":
        return "缺答案，没勾「缺答案先试交」"
    if info.get("error"):
        return f"出错 {info['error']}"
    if info.get("already"):
        return "之前交过"
    if info.get("redo_skipped"):
        return str(info["redo_skipped"])
    if info.get("missing"):
        return f"缺 {len(info['missing'])} 题答案"
    return "没走到交卷"


def _probe_allowed(att: dict[str, Any]) -> tuple[bool, str]:
    """试交前必须过的一道闸：这张卷子交完之后还剩不剩重做机会。

    试交的本质是「先故意交一次换正确答案，再重做交满分」，所以至少需要
    **两次**提交机会：一次试交、一次正式交。只剩一次或页面写明只能提交一次
    的章节测验，试交等于把这张卷子永久锁在低分上，绝对不能交。

    `quiz.attempt_left()` 拿不到确切次数时按保守处理：
    - 页面有「重做」入口 → 放行（重做按钮在，说明还能再来一次）
    - 连「重做」都没有 → 不放行
    """
    left, once = att.get("left"), bool(att.get("once"))
    if once:
        return False, "页面写明只能提交一次，禁止试交"
    if left is not None:
        if int(left) <= 1:
            return False, f"只剩 {left} 次提交机会，试交后就没法重做了"
        return True, f"还有 {left} 次"
    if att.get("hasRedo"):
        return True, "页面有「重做」入口（没报剩余次数）"
    return False, "页面既没报剩余次数，也没有「重做」入口"


async def _quiz_probe_round(ctx: TaskCtx, page, chapter: str,
                            qs: list[Any], info: dict[str, Any]) -> dict[str, Any]:
    """先猜着交一次（每道选择题都点上）→ 从成绩页抄正确答案 → 重做 → 交满分。

    为什么必须先猜：学习通交卷前会跑 `toadd()` 逐题检查隐藏域，只要有一题空着
    就弹「您还有未做完的 XXXX」，我们点 popno 中止，这张卷根本交不上去，
    成绩页就不会出现，也就抄不到正确答案。所以空着的选择题先随便点一个。

    只在题目 100% 覆盖后才会第二次交卷；否则保留第一次的结果，不留半成品。

    进来之前调用方必须已经用 `_probe_allowed()` 确认过还有重做机会；这里再查
    一遍是因为这个函数还可能被别处调用，闸门不能只装在调用点。
    """
    out: dict[str, Any] = {}
    try:
        frame0 = await quiz.find_work_frame(page)
        if frame0 is not None:
            att = await quiz.attempt_left(frame0)
            ok, why = _probe_allowed(att)
            if not ok:
                out["probe_skipped"] = why
                ctx.log(f"{chapter}：取消试交 —— {why}",
                        level="warn", code="probe_blocked_no_retry",
                        data={"attempt": att})
                return out
        # 空卷可能被服务端拒（"还有题目未作答"），所以先把每道题都点上一个"猜"的答案，
        # 保证这张卷能被判分、结果页才吐正确答案。
        guess: dict[int, str] = {}
        for i, q in enumerate(qs, 1):
            known = qbank.get(q.stem, q.qtype, q.options)
            if known:
                guess[i] = known
            elif q.qtype == 3:
                guess[i] = "true"
            else:
                guess[i] = (q.letters[0] if q.letters else "A")
        if frame0 is not None:
            await quiz.fill_all(frame0, qs, quiz.plan_from_letters(qs, guess))
        first = await quiz.submit(None, page)
    except Exception as exc:  # noqa: BLE001
        out["probe_error"] = f"{type(exc).__name__}: {exc}"
        return out
    out["probe_score"] = first.get("score")
    learned = qbank.learn_from_result(first.get("items") or [], qs,
                                      source=f"probe:{chapter}")
    out["probe_learned"] = learned
    ctx.log(f"{chapter}：缺答案，先试交一次换正确答案 —— 得分 {first.get('score')}，"
            f"抄回 {learned} 题（题库共 {qbank.stats()['count']} 题）",
            data={"score": first.get("score"), "learned": learned}, level="warn")

    answers = {i: qbank.get(q.stem, q.qtype, q.options)
                   for i, q in enumerate(qs, 1)}
    left = [i for i, a in answers.items() if not a]
    if left or not first.get("ok"):
        out["redo_skipped"] = f"还有 {len(left)} 题没答案"
        return out

    frame = await quiz.redo(page, timeout_ms=25_000)
    if frame is None:
        out["redo_skipped"] = "点不到「重做」"
        ctx.log(f"{chapter}：抄到答案但重做入口没出来，先停在成绩页", level="warn")
        return out
    items2 = await quiz.questions(frame)
    plan = quiz.plan_from_letters(items2, {i: qbank.get(q.stem, q.qtype, q.options)
                                           for i, q in enumerate(items2, 1)})
    filled = await quiz.fill_all(frame, items2, plan)
    out["redo_filled"] = sum(1 for x in filled if x.get("ok"))
    second = await quiz.submit(frame, page)
    out["score"] = second.get("score")
    out["submit"] = {"ok": second.get("ok")}
    ctx.log(f"{chapter}：重做后交卷，得分 {second.get('score')}"
            f"（填 {out['redo_filled']}/{len(items2)}）",
            data={"score": second.get("score")}, level="info")
    return out


@handler("homework")
async def homework(ctx: TaskCtx) -> dict[str, Any]:
    """作业整卷作答 = answer_helper，默认自动交卷。

    ⚠️ 现状：handler 已接（P1b 把插件的 solve 请求导到号池网关后链路是通的），
    但产品上还没验收，`api/app.py` 的 DISABLED_KINDS 把 homework/exam 挡在
    下拉和 POST 之外。要放开就从那里删掉这两个名字，这里的实现不用动。

    直接委托给 answer_helper，不再自己维护一套 DOM 填表逻辑。
    """
    p = dict(ctx.payload)
    p.setdefault("tool", "解题助手")
    # 作业可以放心交卷：answer_helper 会读插件设置里的 autoSubmitWork
    # ⚠️ 用 or {} ：payload 里显式写 "settings": null（前端清空过设置就会这样）
    # 时 setdefault 不会替换 None，接下来 [] 赋值直接 TypeError: NoneType。
    p["settings"] = dict(p.get("settings") or {})
    p["settings"]["autoSubmitWork"] = p.get("auto_submit", "auto")
    ctx.payload = p
    return await answer_helper(ctx)


@handler("exam")
async def exam(ctx: TaskCtx) -> dict[str, Any]:
    """考试整卷作答 = answer_helper，默认**只作答不自动交卷**。

    和作业的区别只有一处默认值：`auto_submit` 默认 "normal"，即插件把整卷
    答完就停下，留给人工核对后再点交卷。想全自动就显式传 auto_submit="auto"。
    """
    p = dict(ctx.payload)
    p.setdefault("tool", "解题助手")
    # 同上：settings 可能是显式 null，setdefault 不会替换它。
    p["settings"] = dict(p.get("settings") or {})
    p["settings"]["autoSubmitWork"] = p.get("auto_submit", "normal")
    ctx.payload = p
    out = await answer_helper(ctx)
    out["auto_submit"] = p["settings"]["autoSubmitWork"]
    return out


@handler("answer_helper")
async def answer_helper(ctx: TaskCtx) -> dict[str, Any]:
    """整卷作答：把作业/考试页交给插件自己的「解题助手」跑完。

    和 `brush`（直连驱动）的区别：这里不解析 DOM、不填表、不自己组请求，
    只做三件事 —— 预置插件设置、把面板点开、盯进度。题目识别、答案回填、
    自动交卷全部是插件内部逻辑（题型 0-15 全覆盖，含图片题走截图），
    比 brushctl 自己的 quiz.py 强得多。

    插件发出的 `/dxai/submit/exercise/solve` 已经被 patch_ext 的 P1b 改向
    `http://127.0.0.1:8787/dxst`，由网关借号代打并按 errNo 换号，
    浏览器里不需要任何搜题酱登录态。

    payload:
      url:            作业/考试页地址（优先），没给就用 exam_url / course_url
      tool:           打开面板用的工具条按钮，默认「解题助手」
      settings:       额外写进 chrome.storage 的设置
      fake_login:     是否伪造插件登录态解锁 UI，默认 True
      wait_s:         最长等多久（秒），默认 3600
      idle_stop_s:    连续多久题号没动就认为卡住并收工，默认 180
      keep_page:      跑完不关页面（调试用）
    """
    p = ctx.payload
    preset = ctx.presets()
    url = p.get("url") or preset.get("exam_url") or preset.get("course_url")
    if not url:
        raise ValueError(f"平台 {ctx.platform} 没有 exam_url/course_url，也没在 payload 里给 url")

    page = await ctx.slot.new_page(url, uj(ctx.learner.get("cookies"), []), clean=True)
    ctx.log(f"已打开 {url}", data={"slot": ctx.slot.index})

    seeded = await sidebar.seed_settings(ctx.slot, p.get("settings"))
    ctx.log(f"插件设置已预置 {len(seeded)} 项", data=seeded)
    if p.get("fake_login", True):
        r = await sidebar.fake_login(ctx.slot, uname=str(ctx.learner.get("label") or "brushctl"))
        ctx.log(f"解锁插件 UI：{r.get('ok')}", data=r, level="info" if r.get("ok") else "warn")

    ready = preset.get("exam_ready") or preset.get("ready") or ["body"]
    hit = await wait_any_selector(page, ready, int(p.get("ready_timeout_ms", 90_000)))
    if hit:
        ctx.log(f"题目页就绪，命中选择器 {hit}")
    else:
        ctx.log("题目容器选择器全部超时，继续尝试（可能只是改版）", level="warn")

    tool = str(p.get("tool") or "解题助手")
    click = await sidebar.click_tool(page, tool)
    ctx.log(f"「{tool}」面板已打开" if click.get("ok") else f"点不到「{tool}」",
            data=click, level="info" if click.get("ok") else "warn")

    started = await sidebar.press_start(page, float(p.get("start_timeout_s", 20)))
    if not started.get("ok"):
        raise RuntimeError(f"点不到面板里的「{sidebar.START_TEXT}」：{started}")
    ctx.log("解题助手已启动" + ("（本来就在跑）" if started.get("already") else ""),
            data=started)

    ka = await keepalive(page, 20.0)
    limit = float(p.get("wait_s", 3600))
    step = float(p.get("probe_every_s", 10))
    idle_stop = float(p.get("idle_stop_s", 180))
    elapsed = 0.0
    last_sig: tuple | None = None
    idle = 0.0
    st: dict[str, Any] = {}
    reason = "timeout"
    try:
        while elapsed < limit:
            await asyncio.sleep(step)
            elapsed += step
            st = await sidebar.panel_status(page)
            sig = (st.get("answered"), st.get("total"), st.get("ended"))
            if sig == last_sig:
                idle += step
            else:
                idle = 0.0
                last_sig = sig
            ctx.log(f"解题助手 {int(elapsed)}/{int(limit)}s 题号 "
                    f"{st.get('answered')}/{st.get('total')}",
                    level="debug", data=st)
            ctx.progress({"stage": "解题助手", "percent": None,
                          "answered": st.get("answered"), "total": st.get("total")})
            if st.get("ended"):
                reason = "ended"
                break
            if idle >= idle_stop:
                reason = "idle"
                ctx.log(f"题号 {int(idle_stop)} 秒没动，收工（可能额度用尽或遇上不支持的题型）",
                        level="warn", data=st)
                break
    finally:
        ka.cancel()

    if p.get("stop_when_done", True) and st.get("running"):
        # 还在跑就再点一次（同一个按钮的语义是"结束运行解题助手"），
        # 不这么做的话页面一关，插件那边的状态会留在"运行中"。
        try:
            await sidebar.press_start(page, 10)  # 已在跑 -> 返回 already
        except Exception:  # noqa: BLE001
            pass

    out = {"url": url, "tool": tool, "click": click, "start": started,
           "reason": reason, "elapsed_s": round(elapsed, 1), "panel": st}
    if p.get("keep_page", False):
        return out
    await page.close()
    return out


def get_config_max_rotate() -> int:
    from ..config import get_config
    return get_config().pool.max_rotate


# ---------------------------------------------------------------- 一键扫题
#
# 需求：「把一门课的章节测验的正确题都存到题库，只加对的题，千万不要把错的
# 扫进去，并且只保留题干和答案的文字，不要用 abcd 去匹配」。
#
# 做法：逐节打开「章节测验」分页 → 进成绩页 → 读每题的「我的答案 + 选项原文
# + 得分」→ 交给 `qbank.learn_verified()` 按「这题满分」筛 → 字母换成选项原文。
#
# 为什么靠**成绩页**而不是答题页：答题页只给题面和空答案；成绩页才有
# 「我的答案」「得分」，而这两样正是判断对错的依据。
#
# ⚠️ 只读不写：扫题**不会**替你交卷、也不会重做。它只收「已经交过且答对」的题。
# 这也决定了它的定位：先把课刷完（或人工做过），再用扫题把正确答案沉淀下来。


@handler("scan_quiz")
async def scan_quiz(ctx: TaskCtx) -> dict[str, Any]:
    """把一门课里**已经答对的**章节测验题，按文字入题库。"""
    p = ctx.payload
    only = [str(x).strip() for x in (p.get("only_chapters") or []) if str(x).strip()]
    dry = bool(p.get("dry_run"))
    limit = int(p.get("limit") or 0)

    await ctx.slot.claim(ctx.learner.get("id"))
    # 这一个 page 只用来「读目录」。读完立刻关掉 —— 真正扫题时每节另开新 page
    # （见下面循环里的说明：同一个 page 反复导航 60+ 次会卡死渲染进程）。
    catalog_page = await ctx.slot.new_page(chaoxing.COURSES_URL,
                                           uj(ctx.learner.get("cookies"), []))
    try:
        course = await _resolve_course(ctx, catalog_page)
        ctx.log(f"扫题课程：{course['name']}（{course.get('ext_id')}）",
                data={"course_id": p.get("course_id")})
        await chaoxing.open_course(catalog_page, course)
        nodes = await chaoxing.chapters(catalog_page)
        if not nodes:
            raise RuntimeError("没读到目录（章节页可能没加载出来）")
    finally:
        try:
            await catalog_page.close()
        except Exception:  # noqa: BLE001
            pass
    try:
        queue = [n for n in nodes if not only or any(x in n["txt"] for x in only)]
        if limit > 0:
            queue = queue[:limit]
        ctx.log(f"目录 {len(nodes)} 节，本次扫 {len(queue)} 节"
                + (f"（只扫：{', '.join(only)}）" if only else "")
                + ("【dry-run 只统计不入库】" if dry else ""),
                code="scan_plan", data={"total": len(nodes), "scan": len(queue)})

        total_added = 0
        open_fails = 0
        scanned = with_quiz = skipped_no_quiz = 0
        details: list[dict[str, Any]] = []
        cookies = uj(ctx.learner.get("cookies"), [])

        # ★ 每节一个**全新的 page**，扫完立即关掉。
        #
        # 用户口径（2026-12-11）：「你点进某个章节，扫完这个章节的测验后把这个
        # 章节页面关掉，再打开下一个章节重复，不就完了吗」
        # —— 就该这么做。之前整门课复用同一个 page，实测两遍对照：
        #
        #     第1遍（全新浏览器）            34 节全通，92 秒
        #     第2遍（同一浏览器、同一 page）  卡在 5.5，20 节就挂
        #
        # 两遍 frames 一直是 2、chrome 进程数一直 12、内存 1.6GB 不涨 ——
        # 不是页面累积、不是内存泄漏，而是**同一个 page 被反复导航
        # （34 节 × 2 次 goto = 68 次）之后渲染进程自己坏了**。
        # 卡死时 `page.evaluate("1+1")` 也 TimeoutError，`goto about:blank`
        # 也超时，只能换 page 才恢复。
        #
        # 所以：一节一个 page。开销是每节多一次 `new_page`（约 0.3~0.8 秒），
        # 比整门课跑到一半整段作废划算得多。
        for i, node in enumerate(queue, 1):
            ctx.progress({"course": course["name"], "index": i, "total": len(queue),
                          "chapter": node["txt"], "percent": int(i * 100 / max(1, len(queue))),
                          "stage": "扫题中"})
            page = None
            try:
                page = await ctx.slot.new_page(chaoxing.COURSES_URL, cookies)
                try:
                    await chaoxing.open_course(page, course,
                                               goto_timeout_ms=25_000,
                                               goto_tries=1)
                except Exception as exc:  # noqa: BLE001  进不了课程，跳过这一节
                    open_fails += 1
                    ctx.log(f"{node['txt']}：进不了课程 {type(exc).__name__}，跳过",
                            level="debug", code="scan_reload_fail")
                    if open_fails >= 3:
                        ctx.log(f"连续 {open_fails} 节进不了课程，本轮扫题提前结束",
                                level="warn", code="scan_open_fail")
                        break
                    continue

                opened = await chaoxing.open_chapter(
                    page, node, ready_timeout=6.0, cards_wait=4.0)
                if not opened:
                    # 打不开就是打不开 —— 新 page 已经把「目录 frame 失效」
                    # 这条路堵掉了（每次都是刚进课程页，目录一定在）。
                    open_fails += 1
                    if open_fails == 3:
                        ctx.log(f"连续 {open_fails} 节没打开内容，重载课程目录",
                                level="warn", code="scan_open_fail")
                    continue
                open_fails = 0
                scanned += 1

                # 和刷课那边用同一个判据：分页名 **或** 任务点类型。
                # 实测「国家安全教育」9.5 章节测试整节只有一个分页叫 `1`，
                # 只看分页名会把 47 节全判成「无测验」。
                if not await chaoxing.has_quiz_attach(page):
                    skipped_no_quiz += 1
                    continue

                # 扫题时答题页/成绩页通常 1.5~4 秒就出来；等满 12 秒只发生在
                # 「平台把 work iframe 拦了」的情况下，多等也没用。
                test_frame = await chaoxing.open_chapter_test(page, node,
                                                              timeout_ms=6_000)
                if test_frame is None:
                    ctx.log(f"{node['txt']}：没等到答题/成绩页", level="warn",
                            code="scan_no_frame")
                    continue
                with_quiz += 1
                if not quiz.is_result(test_frame):
                    # 没交过的卷子：这里**不替你交**，只记一条
                    ctx.log(f"{node['txt']}：测验还没交过，跳过（先刷完这节再来扫）",
                            level="info", code="scan_not_submitted")
                    continue
                res = await quiz.read_result(test_frame)
                paper = None
                try:
                    paper = float(res.get("score")) if res.get("score") is not None else None
                except (TypeError, ValueError):
                    paper = None
                items = res.get("items") or []
                if not items:
                    ctx.log(f"{node['txt']}：成绩页没解析出题目", level="warn",
                            code="scan_empty")
                    continue
                # 判对错只看每题成绩页上有没有打勾（`_is_correct`），
                # `paper` 只进日志。见 qbank._is_correct 的注释。
                got = qbank.learn_verified(
                    items, paper, source=f"scan:{course.get('ext_id')}:{node['txt'][:24]}",
                    dry_run=dry)
                total_added += got["added"]
                details.append({"chapter": node["txt"], "paper": paper,
                                "items": len(items), **{k: got[k] for k in ("added", "skipped")}})
                ticks = sum(1 for x in items if x.get("correct"))
                ctx.log(f"{node['txt']}：{len(items)} 题（打勾 {ticks}），"
                        f"收 {got['added']}，跳过 {len(got['skipped'])}"
                        + (f"（跳过原因：{got['skipped'][0]['why']}）" if got["skipped"] else ""),
                        level="info" if got["added"] else "warn", code="scan_chapter",
                        data={"paper": paper, "added": got["added"],
                              "picked": got["picked"][:12],
                              "skipped": got["skipped"][:12]})
            except Exception as exc:  # noqa: BLE001  单节失败不该终止整门课
                ctx.log(f"{node['txt']}：扫题出错 {type(exc).__name__}: {exc}",
                        level="warn", code="scan_error")
            finally:
                # 这一节的 page 用完就关 —— 不留到下一节，下一节重新开。
                if page is not None and not p.get("keep_page"):
                    try:
                        await page.close()
                    except Exception:  # noqa: BLE001
                        pass

        bank = qbank.stats()
        ctx.log(f"扫题结束：看过 {scanned} 节，其中有测验 {with_quiz} 节，"
                f"无测验 {skipped_no_quiz} 节；入题库 {total_added} 题"
                + ("（dry-run，未写入）" if dry else "")
                + f"。题库现在 {bank['count']} 题",
                code="scan_done",
                data={"scanned": scanned, "with_quiz": with_quiz,
                      "no_quiz": skipped_no_quiz, "added": total_added,
                      "bank_count": bank["count"], "dry_run": dry})
        return {"course": course["name"], "scanned": scanned, "with_quiz": with_quiz,
                "no_quiz": skipped_no_quiz, "added": total_added,
                "bank_count": bank["count"], "dry_run": dry, "chapters": details}
    finally:
        # 每节的 page 都在循环里关掉了；这里只剩「读目录」那个（已在上面关过）。
        # 留一层兜底，防止中途异常漏关。
        if not p.get("keep_page", False):
            try:
                await catalog_page.close()
            except Exception:  # noqa: BLE001  已经关过会抛，忽略
                pass


async def _open_again_safe(page, course, node) -> bool:
    """目录 frame 被顶掉时先回课程页，再打开这一节。"""
    try:
        if chaoxing.catalog_frame(page) is None:
            await chaoxing.open_course(page, course)
        return await chaoxing.open_chapter(page, node)
    except Exception:  # noqa: BLE001
        return False
