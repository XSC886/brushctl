"""Reuse completion verified in the content page while the catalog is unchanged."""
from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..db import db, j


class ChapterCompletion:
    def __init__(self, learner_id: int | None, course: dict[str, Any]) -> None:
        self.learner_id = learner_id
        self.course_id = str(course.get('ext_id') or course.get('courseId') or '')
        self.clazz_id = str(course.get('clazzid') or '')
        self.cpi = str(course.get('cpi') or '')
        self.scope = (self.learner_id, self.course_id, self.clazz_id, self.cpi)
        self.enabled = all(self.scope)
        self.known = {}
        self._pending: set[asyncio.Task] = set()

    async def load(self) -> None:
        if self.enabled:
            rows = await asyncio.to_thread(db().rows,
                'SELECT chapter_id, catalog_signature FROM chapter_completion'
                ' WHERE learner_id=? AND course_id=? AND clazz_id=? AND cpi=?', self.scope)
            self.known = {row['chapter_id']: row['catalog_signature'] for row in rows}

    async def flush(self) -> None:
        if self._pending:
            await asyncio.gather(*tuple(self._pending), return_exceptions=False)

    def _signature(self, node: dict[str, Any]) -> str | None:
        if (not self.enabled or not node.get('chapter_id') or
                node.get('course_id') != self.course_id or node.get('clazz_id') != self.clazz_id):
            return None
        return j([node.get('catalog_counts'), node.get('catalog_totals')])

    def contains(self, node: dict[str, Any]) -> bool:
        """缓存里记着「这节确认过完成」吗。

        但目录页的实时判断永远压过缓存：只要这一节目录里还挂着
        「N 个待完成任务点」（catalog_status == 'pending'），缓存一律不算数。

        这条不是保险，是修 bug。cards 里的 `ans-job-finished` 是前端按观看时长
        立刻渲染的假标记，若拿它写缓存，一节都没播的视频会被当成已完成，整门课
        几秒「刷完」而一节没动。缓存可以省掉重复打开页面的
        开销，但不能否决目录的实时状态。
        """
        if node.get('catalog_status') == 'pending':
            return False
        signature = self._signature(node)
        return signature is not None and self.known.get(node['chapter_id']) == signature

    @staticmethod
    def confirmed_by_catalog(state: dict[str, Any] | None) -> bool:
        """目录页说这节「没有任何待完成任务点」才算完成。

        判据：`catalog_points_yi` 全部为 0（或压根没有这个计数器）**且**
        页面挂了 `icon_yiwanc`。只要还剩 1 个待完成任务点，就不是完成 ——
        视频播放到 90% 但弹题没答/章节测验没做，目录里照样写「1 个待完成任务点」。
        """
        if not state:
            return False
        if not state.get('catalog_done'):
            return False
        return int(state.get('pending') or 0) <= 0

    def catalog_query(self, page) -> dict[str, str] | None:
        """当前页有没有「本门课的目录 frame」，有就返回它的 query。

        为什么校验目录 frame 而不是顶层 `page.url`：调用方最常走的路径是
        `chaoxing.open_course(page, course, force=True)` 刚回到课程页
        （`/mycourse/studentcourse?courseId=…`），此时 URL 里根本没有
        `chapterid`。老的闸门要求 `page.url` 以 `/mycourse/studentstudy` 结尾
        且 query 带 chapterid，于是**这条最正常的路径永远写不进缓存** ——
        实测 `chapter_completion` 表长期 0 行，缓存等于没生效。

        现在的判据是「据以判定的那份目录，确实是这门课的目录」：
        至少一个 `mycourse/studentcourse` frame，且它 query 里若写了
        `courseid`/`clazzid` 就必须与本课程一致（学习通不同子域写法不一样，
        缺字段时不做无谓否决 —— 宁可少否决，也不要把真结果挡掉）。
        """
        found = None
        for frame in getattr(page, 'frames', ()) or ():
            frame_url = getattr(frame, 'url', '') or ''
            if 'mycourse/studentcourse' not in frame_url:
                continue
            query = {key.lower(): values[0]
                     for key, values in parse_qs(urlsplit(frame_url).query).items()}
            if query.get('courseid') and query['courseid'] != self.course_id:
                return None
            if query.get('clazzid') and query['clazzid'] != self.clazz_id:
                return None
            if found is None:
                found = query
        return found

    def _attaches_fit(self, node: dict[str, Any], marks: dict[str, Any]) -> bool:
        """内容页看到的任务点数，够不够覆盖目录声明的任务点数。

        这条守卫原来的写法是
        `any(count > marks['total'] for count in catalog_counts + catalog_totals)`，
        而所有调用点传的都是 `{"done": True, "total": 0}`（"目录已经确认了，
        内容页的数量不重要"）—— 于是只要目录里 `catalog_totals` 有一个 1，
        守卫恒真，`record()` **永远返回 False**。实测 `chapter_completion`
        长期 0 行、`chapter_plan` 永远报「内容页曾确认 0 节」，就是它。

        现在的口径：
          * 目录没给可读的总数（`catalog_totals` 全 None）→ 不做交叉校验；
          * 调用方没传「内容页看到了几个任务点」（`attaches` 缺省、或给了 0）
            → 不做交叉校验，直接采信目录的判定（目录是权威源）。
            0 在这里表示"没数过"，不是"数了发现是 0"；
          * 传了就比：内容页只看到目录声明的一部分 → 说明这一节的
            cards 没加载全，不能据此写「已完成」。
        """
        totals = [t for t in (node.get('catalog_totals') or []) if isinstance(t, int)]
        declared = sum(totals) if totals else None
        seen = marks.get('attaches', marks.get('total'))
        try:
            seen = int(seen) if seen is not None else 0
        except (TypeError, ValueError):
            seen = 0
        if declared is None or seen <= 0:
            return True
        return seen >= declared

    def record(self, node: dict[str, Any], page, marks: dict[str, Any]) -> bool:
        """把「已确认完成」写进缓存。

        只认 `marks['done']`，而这个字段必须由**目录页**给出
        （见 `ChapterCompletion.confirmed_by_catalog`）。不能用 cards 里的
        `ans-job-finished` —— 那是前端按观看时长立刻渲染的假标记。
        """
        signature = self._signature(node)
        if signature is None or not marks.get('done'):
            return False
        if not self._attaches_fit(node, marks):
            return False
        if self.catalog_query(page) is None:
            return False
        insert = ("INSERT INTO chapter_completion VALUES (?,?,?,?,?,?)"
                  " ON CONFLICT(learner_id, course_id, clazz_id, cpi, chapter_id)"
                  " DO UPDATE SET catalog_signature=excluded.catalog_signature")
        task = asyncio.create_task(asyncio.to_thread(
            db().exec, insert, (*self.scope, node['chapter_id'], signature)))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        self.known[node['chapter_id']] = signature
        return True


def plan_chapters(nodes: list[dict[str, Any]], completion: ChapterCompletion):
    """把目录分成「要去做」「读不出状态」「已完成」三桶。

    `catalog_status` 三种值：

      * `done`    挂 `icon_yiwanc`（绿勾）→ 跳过
      * `pending` 计数器 > 0，真有任务点要做 → 排队
      * `yellow`  计数器读到 0 但**没有** `icon_yiwanc` → **黄点，未完成**，也要排队

    2026-12-11 实测「国家安全教育（2026秋季）」：47 节可点开的节里 26 节是黄点。
    这类节平台按「访问过」记完成 —— 点开一次、什么都不用做，回目录就变绿。
    所以它们必须进队列，不能被当成已完成跳过。原来的写法只让 `pending` 进
    `pending` 桶，`yellow` 落进 `unknown`（不排队），于是这 26 节永远刷不到。
    """
    pending, unknown, completed = [], [], []
    for index, node in enumerate(nodes, 1):
        if node.get('catalog_done'):
            source = 'catalog_done'
        elif completion.contains(node):
            source = 'content_confirmed'
        else:
            status = node.get('catalog_status')
            if status in ('pending', 'yellow'):
                pending.append((index, node))
            else:
                unknown.append((index, node))
            continue
        completed.append({'index': index, 'chapter': node['txt'], 'ok': True, 'skipped': source})
    return pending, unknown, completed
