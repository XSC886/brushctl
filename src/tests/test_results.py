"""Chapter result regression tests using only fake browser observations."""
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from brushctl.engine import tasks


class TestChapterResults(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        # learner 是 ChapterCompletion 用来定位「这一节以前确认过完成吗」的键，
        # 没有它 _brush_on_page 会在第一行就 AttributeError。
        self.ctx = SimpleNamespace(payload={"chapter_retry": 0, "bank_only": True,
                                            # 目录记帐等待是真实行为，但测试不该真睡：
                                            # 让 `_catalog_settle` 退回「只读一次目录」。
                                            "catalog_settle_rounds": 0},
                                   learner={"id": 3},
                                   log=Mock(), progress=Mock())
        self.page = object()
        stack.enter_context(patch.object(tasks, "_resolve_course",
                                         AsyncMock(return_value={"name": "离线课程"})))
        stack.enter_context(patch.object(tasks.chaoxing, "open_course", AsyncMock()))
        stack.enter_context(patch.object(tasks.chaoxing, "catalog_frame", return_value=object()))
        for name in ("chapters", "open_chapter", "marks", "attach_frames", "cards_alive"):
            setattr(self, name, stack.enter_context(patch.object(tasks.chaoxing, name, AsyncMock())))
        # 打开章节后要先把分页切到「真的有任务点」的那一页。测试里的假 chapter
        # 没有分页，直接回 `count=0`（等价于「当前页就是有任务点那一页」）。
        stack.enter_context(patch.object(
            tasks.chaoxing, "ensure_attach_tab",
            AsyncMock(return_value={"tab": None, "count": 0, "switched": False, "tabs": 0})))
        # 「这节有没有测验」现在看分页名 **或** 任务点类型（见 has_quiz_attach）。
        # 假 chapter_tabs 在测试里没有真实 DOM，直接返回 False。
        self.has_quiz = stack.enter_context(
            patch.object(tasks.chaoxing, "has_quiz_attach", AsyncMock(return_value=False)))
        # 目录页状态是「这一节到底做完没有」的唯一权威来源。默认给"还剩 1 个
        # 待完成任务点"，测试要跳过某节时再按调用顺序喂 catalog_done。
        self.chapter_state = stack.enter_context(
            patch.object(tasks.chaoxing, "chapter_state", AsyncMock()))
        # 默认按「还没做完」回答，免得未显式赋值的用例拿到一个 AsyncMock 协程
        # 去参与 int() 比较。
        self.chapter_state.return_value = self.UNDONE
        stack.enter_context(patch.object(tasks.video, "state",
                                         AsyncMock(return_value={"dur": 120, "t": 0})))
        # 必须给具体返回值：AsyncMock() 的默认返回是 AsyncMock 对象，
        # 拿它 .get('ok') 会造出一个没人 await 的协程（顺带永远为真）。
        stack.enter_context(patch.object(tasks.video, "ensure_playing",
                                         AsyncMock(return_value={"ok": True, "t": 0, "dur": 120})))
        self.watch = stack.enter_context(patch.object(tasks.video, "watch", AsyncMock()))
        self.chapter_test = stack.enter_context(patch.object(tasks, "_chapter_test", AsyncMock()))

    DONE = {"catalog_done": True, "pending": 0, "totals": [1], "has_counters": True}
    UNDONE = {"catalog_done": False, "pending": 1, "totals": [1], "has_counters": True}

    async def run_course(self, *titles, do_test=False):
        self.chapters.return_value = [{"txt": title} for title in titles]
        return await tasks._brush_on_page(self.ctx, self.page, rate=1.0, do_test=do_test)

    async def test_open_failures_return_structured_results_and_zero_completion(self):
        self.open_chapter.return_value = False
        result = await self.run_course("同名章节", "同名章节")

        self.assertEqual((result["total"], result["completed"], result["skipped"], result["left"]),
                         (2, 0, 0, 2))
        self.assertEqual(result["chapters"], [
            {"index": 1, "chapter": "同名章节", "ok": False, "left": "打开失败"},
            {"index": 2, "chapter": "同名章节", "ok": False, "left": "打开失败"},
        ])
        self.assertEqual(result["details"], [])
        self.marks.assert_not_awaited()
        self.assertEqual(self.ctx.progress.call_args.args[0]["percent"], 0)
        self.assertEqual(self.ctx.progress.call_args.args[0]["stage"], "有未完成章节")

    async def test_completed_chapter_excludes_failed_attachment_and_quiz_details(self):
        self.open_chapter.return_value = True
        self.marks.side_effect = [{"done": False}] * 5
        # 第 1 节目录说做完了 → 跳过；第 2 节主判/收尾/交卷后都还没完，
        # 重开一次再问目录才变成完成。
        self.chapter_state.side_effect = [
            self.DONE, self.UNDONE, self.UNDONE, self.UNDONE, self.DONE]
        self.attach_frames.return_value = [
            {"idx": 0, "frame": object(), "module": "video", "fin": False},
            {"idx": 1, "frame": object(), "module": "work", "fin": False},
        ]
        self.watch.return_value = {"ok": False, "err": "timeout"}
        self.cards_alive.return_value = True

        async def record_quiz(_ctx, _page, chapter, details):
            details.append({"chapter": chapter, "quiz": {"status": "checked"}})
            # 必须明确「交了卷」：2026-12-04 起「交卷后重开核对」这条路
            # 只在 `_quiz_submitted(info)` 为真时才走 —— 只存草稿的节不会
            # 因为重开一次而变绿，以前无条件重开等于白等一轮（~19 秒）。
            return {"submit": {"ok": True}}

        self.chapter_test.side_effect = record_quiz
        result = await self.run_course("已完成", "最终核验通过", do_test=True)

        self.assertEqual((result["total"], result["completed"], result["skipped"], result["left"]),
                         (2, 2, 1, 0))
        self.assertEqual(result["chapters"], [
            {"index": 1, "chapter": "已完成", "ok": True, "skipped": "catalog_confirmed"},
            {"index": 2, "chapter": "最终核验通过", "ok": True},
        ])
        # 目录确认整节做完的那一节不再进去做测验，所以少一条 details
        self.assertEqual(len(result["details"]), 2)
        # 第 1 节被目录判为已完成 → 直接跳过，不再进去做测验，
        # 所以 details[0] 已经是第 2 节的播放记录。
        self.assertEqual(result["details"][0]["err"], "timeout")
        self.assertEqual(self.ctx.progress.call_args.args[0]["percent"], 100)

    async def test_successful_attachment_without_completion_mark_does_not_count(self):
        self.open_chapter.return_value = True
        self.marks.side_effect = [{"done": False}, {"done": False}, {"done": False}]
        self.chapter_state.side_effect = [self.DONE, self.UNDONE, self.UNDONE]
        self.attach_frames.return_value = [
            {"idx": 0, "frame": object(), "module": "video", "fin": False},
        ]
        self.watch.return_value = {"ok": True}
        result = await self.run_course("已完成", "仍未完成")

        self.assertEqual((result["total"], result["completed"], result["skipped"], result["left"]),
                         (2, 1, 1, 1))
        # `left` 是短标签（面板与统计按值判断），具体原因另放 `note`：
        # 「剩 N 个任务点（类型），目录标 M 个未完成」。
        self.assertEqual(result["chapters"][1],
                         {"index": 2, "chapter": "仍未完成", "ok": False, "left": "未完成",
                          "note": "剩 1 个任务点（video），目录标 1 个未完成"})
        self.assertTrue(result["details"][0]["ok"])
        self.assertEqual(self.ctx.progress.call_args.args[0]["percent"], 50)

    async def test_unsupported_attachment_is_reported_not_counted_as_failure(self):
        """整节只剩 zt/vote 这种脚本做不了的任务点时，要单独标出来。

        以前它会混在 left 里 → 整门课判 failed → 30 分钟后重刷整门课，
        每一轮都在同一节上白跑。
        """
        self.open_chapter.return_value = True
        self.marks.return_value = {"done": False, "total": 1, "finished": 0,
                                   "task_text": "任务点 0/1"}
        self.attach_frames.return_value = [
            {"idx": 0, "frame": object(), "module": "other", "fin": False,
             "src": "https://mooc1.chaoxing.com/ananas/modules/zt/vote/index-pc-new.html"},
        ]

        result = await self.run_course("投票节")

        self.assertEqual(result["left"], 0)
        self.assertEqual(result["unsupported"], 1)
        self.assertEqual(result["chapters"][0]["left"], "需手动完成")
        self.assertEqual(len(result["chapters"][0]["unsupported"]), 1)

    async def test_video_left_over_still_counts_as_unfinished(self):
        """视频没播完时不能算成「需手动完成」，那还是我们的锅。"""
        self.open_chapter.return_value = True
        self.marks.return_value = {"done": False, "total": 2, "finished": 1}
        self.attach_frames.return_value = [
            {"idx": 0, "frame": object(), "module": "video", "fin": False},
            {"idx": 1, "frame": object(), "module": "other", "fin": False},
        ]
        self.watch.return_value = {"ok": False, "err": "timeout"}
        self.cards_alive.return_value = True

        result = await self.run_course("视频没播完")

        self.assertEqual(result["left"], 1)
        self.assertEqual(result["unsupported"], 0)
        self.assertEqual(result["chapters"][0]["left"], "未完成")


class TestAttachTabSwitch(IsolatedAsyncioTestCase):
    """「任务点在别的分页里」必须是**切过去**，不能判成「这节没有任务点」。

    实测「创新思维训练」（course 268921504）24 节全部踩中：
    一节的分页是 `1学习目标 / 2视频 / 3章节测验`，打开时默认激活「学习目标」，
    那一页 cards 里 `.ans-attach-ct` 是 0 个 —— 视频任务点在「2视频」页。
    """

    async def asyncSetUp(self):
        from contextlib import ExitStack
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.ctx = SimpleNamespace(payload={"chapter_retry": 0, "bank_only": True,
                                            "catalog_settle_rounds": 0},
                                   learner={"id": 3}, log=Mock(), progress=Mock())
        self.page = object()
        stack.enter_context(patch.object(tasks, "_resolve_course",
                                         AsyncMock(return_value={"name": "课程"})))
        stack.enter_context(patch.object(tasks.chaoxing, "open_course", AsyncMock()))
        stack.enter_context(patch.object(tasks.chaoxing, "catalog_frame", return_value=object()))
        for name in ("chapters", "open_chapter", "marks", "attach_frames", "cards_alive",
                     "chapter_state", "ensure_attach_tab", "has_quiz_attach",
                     "attaches", "media_tabs"):
            setattr(self, name, stack.enter_context(patch.object(tasks.chaoxing, name, AsyncMock())))
        self.has_quiz_attach.return_value = False
        # 现在主循环遍历**所有分页**（media_tabs），不再只切一页。
        # 测试里统一返回「单页，内容取 attach_frames 的 mock 值」。
        async def _media_tabs(_page, **_kw):
            atts = await self.attach_frames()
            return [{"tab": 1, "text": "", "atts": atts}] if atts else []
        self.media_tabs.side_effect = _media_tabs
        self.open_chapter.return_value = True
        self.cards_alive.return_value = True
        self.attach_frames.return_value = [
            {"idx": 0, "frame": object(), "module": "video", "fin": False}]
        stack.enter_context(patch.object(tasks.video, "state",
                                         AsyncMock(return_value={"dur": 120, "t": 0})))
        stack.enter_context(patch.object(tasks.video, "ensure_playing",
                                         AsyncMock(return_value={"ok": True})))
        stack.enter_context(patch.object(tasks.video, "watch",
                                         AsyncMock(return_value={"ok": True, "done": True})))
        stack.enter_context(patch.object(tasks, "_chapter_test", AsyncMock()))
        # 播完之后会回问服务端 / 补尾 —— 这里让 watch 直接「服务端已认」，
        # 免得走进 `attach_passed`（它要真 page.frames）。测的是切页顺序，
        # 不是补尾逻辑（那块的用例在 test_fixes）。
        stack.enter_context(patch.object(tasks.chaoxing, "attach_passed",
                                         AsyncMock(return_value={"isPassed": True,
                                                                 "playTime": 120,
                                                                 "attDuration": 120})))

    async def test_switches_to_video_tab_then_reads_attaches(self):
        """切页之后 `attach_frames` 才有内容 —— 顺序不能反。"""
        self.chapters.return_value = [{"txt": "5.1 软性思考 2", "chapter_id": "1279456512"}]
        self.marks.return_value = {"done": False, "total": 1, "finished": 0}
        self.media_tabs.side_effect = None
        self.media_tabs.return_value = [{"tab": 2, "text": "2视频", "atts": [
            {"idx": 0, "frame": object(), "module": "video", "fin": False}]}]
        # 目录「没有计数器」也「没挂 icon_yiwanc」→ 不能算完成
        self.chapter_state.return_value = {"pending": 0, "totals": [],
                                           "catalog_done": False, "has_counters": False}

        result = await tasks._brush_on_page(self.ctx, self.page, rate=1.0, do_test=False)

        self.media_tabs.assert_awaited()
        self.assertEqual(result["left"], 1, "读不到目录计数器时不能判成完成")
        self.assertEqual(result["unsupported"], 0)
        self.media_tabs.assert_awaited()
        # 切页日志要留下证据，方便线上排查。单页时不打 attach_tabs，
        # 多页时才打 —— 这里断言「确实读到了 video 任务点」即可。
        self.assertEqual(result["chapters"][0]["ok"], False)

    async def test_catalog_done_still_skips(self):
        """目录**真的**说完成（挂 icon_yiwanc 且 pending<=0）时该跳过。"""
        self.chapters.return_value = [{"txt": "已完结节", "chapter_id": "1"}]
        self.marks.return_value = {"done": False, "total": 1, "finished": 0}
        self.media_tabs.return_value = []
        self.attach_frames.return_value = []
        self.chapter_state.return_value = {"pending": 0, "totals": [1],
                                           "catalog_done": True, "has_counters": True}

        result = await tasks._brush_on_page(self.ctx, self.page, rate=1.0, do_test=False)

        self.assertEqual((result["completed"], result["left"]), (1, 0))
        self.assertEqual(result["chapters"][0]["skipped"], "catalog_confirmed")

    async def test_no_counter_and_no_attach_is_not_completion(self):
        """目录既没计数器、也没 icon_yiwanc、内容页也 0 个 → 绝不能记成完成。

        这就是 2026-12-04 那次回归：`pending` 恒为 0（因为读不到），
        被当成「没有待完成任务点」，24 节全被判完成、一节视频没播。
        """
        self.chapters.return_value = [{"txt": "读不到的一节", "chapter_id": "9"}]
        self.marks.return_value = {"done": False, "total": 0, "finished": 0}
        self.media_tabs.return_value = []
        self.attach_frames.return_value = []
        self.chapter_state.return_value = {"pending": 0, "totals": [],
                                           "catalog_done": False, "has_counters": False}

        result = await tasks._brush_on_page(self.ctx, self.page, rate=1.0, do_test=False)

        self.assertEqual(result["completed"], 0, "读不到目录计数器不能算完成")
        self.assertEqual(result["chapters"][0]["ok"], False)
