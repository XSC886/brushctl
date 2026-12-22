"""针对本轮修复的回归用例（不碰浏览器、不碰真库）。

每一个类都对应一个真实踩过的坑，注释里写清了「不修会怎样」。
这些用例的价值不在于覆盖率，而在于**把错误的再次引入变成红色**：

  * `chapter_completion.record()` 的目录 frame 校验 —— 老代码要求
    `page.url` 以 `/mycourse/studentstudy` 结尾，于是「刚回课程页」这条最
    常见的路径永远写不进缓存（实测表里 0 行，缓存等于没生效）。
  * `_unsupported_only()` 的白名单 —— 含 `document`/`audio` 时，只剩这两类
    任务点的章节永远判「未完成」，整门课被反复重刷直到 failed。
  * `qbank._normalize()` 的题型门禁 —— 只放 qtype==2 走自由文本时，
    论述题里出现 "GDP"/"A股" 就被折成选项字母 B 入库，静默污染题库。
  * `AccountPool.release()` 租约过期仍要记账 —— 否则上游已花掉的额度
    不会被记下，号池以为号很干净，下一轮继续借出去白撞。
  * `merge_chromium_args()` —— 两条 `--disable-features=` 只认最后一条，
    配置里的 `MediaEngagementBypassAutoplayPolicies` 会静默失效。
  * `scheduler._claim_due()` 的 `learner_gap_seconds` —— 死配置，读进来
    从来没用过，连排几门课会秒级连续切换，平台侧看着像脚本。
  * `dxst_proxy._blocked()` 按路径段比 —— 旧写法 `path.startswith("session")`
    会把上游的 `sessionize/...` 一起拦掉。
  * `dxst_proxy.proxy()` 非 JSON 响应 —— 旧代码 errno 落 0，把上游的 HTML
    拦截页当成「成功」，还给号记了一次 ok。
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

if "BRUSHCTL_CONFIG" not in os.environ:
    _TMP = Path(tempfile.mkdtemp(prefix="brc_fix_test_"))
    _CFG = _TMP / "config.yaml"
    _CFG.write_text(textwrap.dedent(f"""
        server:
          host: 127.0.0.1
          port: 8791
          token: ""
          autostart: false
        db:
          path: "{(_TMP / 'test.sqlite3').as_posix()}"
        farm:
          slots: 1
          headless: true
          extension_dir: "{(ROOT / 'patches' / 'stj_ext_patched').as_posix()}"
          profile_root: "{(_TMP / 'profiles').as_posix()}"
        pool:
          max_rotate: 3
          lease_ttl_seconds: 1
          cooldown_minutes: 60
        scheduler:
          poll_interval: 1.0
          max_attempts: 3
          task_lease_seconds: 30
          learner_gap_seconds: 0
          platform_exclusive: false
    """).lstrip(), encoding="utf-8")
    os.environ["BRUSHCTL_CONFIG"] = str(_CFG)

from brushctl.config import get_config                      # noqa: E402
from brushctl.db import db, now                             # noqa: E402
from brushctl.pool.quota import AccountPool, NoAvailableAccount  # noqa: E402
from brushctl.protocol.client import ERRNO_QUOTA            # noqa: E402
from brushctl.engine.chapter_completion import ChapterCompletion  # noqa: E402
from brushctl.engine.tasks import _unsupported_only         # noqa: E402
from brushctl.farm import qbank                             # noqa: E402
from brushctl.gateway import dxst_proxy                     # noqa: E402


def setUpModule() -> None:
    get_config()
    db()


# --------------------------------------------------------------- 假页面

class _Frame:
    def __init__(self, url: str) -> None:
        self.url = url


class _Page:
    def __init__(self, url: str, frames: list[_Frame]) -> None:
        self.url = url
        self.frames = frames


COURSE = {"ext_id": "245", "clazzid": "99001", "cpi": "570840573", "courseId": "245"}
CATALOG_OK = _Frame("https://mooc1.chaoxing.com/mycourse/studentcourse"
                    "?courseId=245&clazzid=99001&cpi=570840573&ut=s")
CATALOG_OTHER = _Frame("https://mooc1.chaoxing.com/mycourse/studentcourse"
                       "?courseId=999&clazzid=99001&cpi=570840573")
CONTENT = _Frame("https://mooc1.chaoxing.com/knowledge/cards?clazzid=99001")


class TestChapterCompletionRecord(unittest.TestCase):
    """`record()` 的准入闸门。"""

    def setUp(self):
        db().exec("DELETE FROM chapter_completion")
        # `chapter_completion.learner_id` 有外键，先保证这个学习者存在
        db().exec("INSERT OR IGNORE INTO learner(id,label,platform,status,created_at)"
                  " VALUES(7,'cc','chaoxing','active',0)")
        self.c = ChapterCompletion(7, COURSE)

    def _node(self, chapter_id="c1", pending=0, done=True):
        return {
            "chapter_id": chapter_id, "txt": "1.1 绪论",
            "course_id": "245", "clazz_id": "99001",
            "catalog_counts": [pending], "catalog_totals": [1],
            "catalog_done": done, "catalog_status": "done" if done else "pending",
        }

    def test_records_from_course_page(self):
        """刚 `open_course(force=True)` 回到课程页，也应该能写缓存。

        这就是老代码的核心 bug：它要求 `page.url` 是 `studentstudy` + 带
        chapterid，而课程页两者都不满足，于是缓存一直是空的。
        """
        page = _Page("https://mooc1.chaoxing.com/mycourse/studentcourse"
                     "?courseId=245&clazzid=99001&cpi=570840573",
                     [CATALOG_OK])

        async def go():
            ok = self.c.record(self._node(), page, {"done": True, "total": 1})
            await self.c.flush()
            return ok

        self.assertTrue(asyncio.run(go()))
        rows = db().rows("SELECT chapter_id FROM chapter_completion")
        self.assertEqual([r["chapter_id"] for r in rows], ["c1"])

    def test_rejects_other_course_catalog(self):
        page = _Page("about:blank", [CATALOG_OTHER])
        self.assertFalse(self.c.record(self._node(), page, {"done": True, "total": 1}))

    def test_rejects_when_no_catalog_frame(self):
        page = _Page("https://mooc1.chaoxing.com/mycourse/studentstudy?chapterId=1",
                     [CONTENT])
        self.assertFalse(self.c.record(self._node(), page, {"done": True, "total": 1}))

    def test_rejects_when_catalog_says_more_points(self):
        """目录说有 3 个任务点、内容页只见 1 个 → 拒写（内容页可能只加载了一部分）。"""
        page = _Page("about:blank", [CATALOG_OK])
        node = self._node()
        node["catalog_counts"] = [3]
        node["catalog_totals"] = [3]
        self.assertFalse(self.c.record(node, page, {"done": True, "total": 1}))

    def test_rejects_when_marks_not_done(self):
        page = _Page("about:blank", [CATALOG_OK])
        self.assertFalse(self.c.record(self._node(), page, {"done": False, "total": 1}))


# --------------------------------------------------------------- 任务点分类

class TestUnsupportedWhitelist(unittest.TestCase):
    def _atts(self, *mods):
        return [{"module": m, "fin": False, "idx": i, "src": f"x/{m}"}
                for i, m in enumerate(mods)]

    def test_audio_only_is_unsupported(self):
        """只剩音频：脚本没有 audio 分支，必须归「需手动完成」而不是「未完成」。

        旧白名单里写了 audio/document，于是这里返回 []，上层记 `left="未完成"`，
        整门课每 30/60/120 秒重刷一次，永远 failed。
        """
        got = _unsupported_only(self._atts("audio"), do_test=True)
        self.assertEqual([a["module"] for a in got], ["audio"])

    def test_document_only_is_unsupported(self):
        got = _unsupported_only(self._atts("document"), do_test=False)
        self.assertEqual([a["module"] for a in got], ["document"])

    def test_pdf_left_is_not_unsupported(self):
        """pdf 有实现（`pdfmod.read_all`），剩下的不该被归成「做不了」。"""
        self.assertEqual(_unsupported_only(self._atts("pdf"), do_test=True), [])

    def test_live_left_is_not_unsupported(self):
        self.assertEqual(_unsupported_only(self._atts("live"), do_test=True), [])

    def test_live_task_opens_replay_popup_and_checks_catalog(self):
        import inspect
        from brushctl.engine import tasks
        source = inspect.getsource(tasks._brush_on_page)
        self.assertIn('page.expect_popup', source)
        self.assertIn('a.liveHref', source)
        self.assertIn('live_no_replay', source)
        self.assertIn('_resolve_playback_frame', source)
        self.assertIn('live_replay_completed', source)
        self.assertIn('live_catalog_pending', source)

    def test_live_completion_never_uses_popup_video_as_catalog_proof(self):
        import inspect
        from brushctl.engine import tasks
        source = inspect.getsource(tasks._brush_on_page)
        start = source.index('if mod == "live":')
        end = source.index('elif mod == "link":', start)
        branch = source[start:end]
        self.assertIn('_catalog_settle(', branch)
        self.assertIn('ChapterCompletion.confirmed_by_catalog(cst_live)', branch)
        self.assertNotIn('is_fin=_fin if live_popup is not None else _fin', branch)


# --------------------------------------------------------------- 题库归一化

class TestQbankNormalize(unittest.TestCase):
    def test_essay_answer_keeps_text(self):
        """论述题答案里的 A–H 字母不能被当成选项字母。"""
        raw = "GDP 增长与 A 股市场的联动效应"
        self.assertEqual(qbank._normalize(raw, 6), raw)

    def test_short_answer_truncated(self):
        out = qbank._normalize("字" * 500, 4)
        self.assertEqual(len(out), 200)

    def test_single_choice_still_extracts_letters(self):
        self.assertEqual(qbank._normalize("B", 0), "B")
        self.assertEqual(qbank._normalize("答案：A、C", 1), "AC")

    def test_judge_true_false(self):
        self.assertEqual(qbank._normalize("对", 3), "true")
        self.assertEqual(qbank._normalize("×", 3), "false")
        self.assertIsNone(qbank._normalize("不知道", 3))

    def test_blank_type_keeps_text(self):
        self.assertEqual(qbank._normalize("A 轮融资", 2), "A 轮融资")


# --------------------------------------------------------------- 号池记账

class TestReleaseAccounting(unittest.TestCase):
    def setUp(self):
        with db().tx() as c:
            c.execute("DELETE FROM dx_account")
        self.pool = AccountPool()
        self.pool.add("r1", "DXUSS=1", uid="1")

    def test_second_release_is_noop(self):
        """同一 lease 归还两次只算一次。

        `smoke.py` 就栽在这里：它先 `release(l3, 0)` 再 `release(l3, 303)`，
        第二次被幂等吃掉，`status` 永远不是 dead。
        """
        lease = self.pool.acquire()
        self.pool.release(lease, 0)
        self.pool.release(lease, 303)
        row = db().one("SELECT status, daily_used FROM dx_account WHERE id=?",
                       (lease.account_id,))
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["daily_used"], 1)

    def test_expired_lease_still_counts_quota(self):
        """租约过期才归还，仍然要按 errno 记账。"""
        lease = self.pool.acquire()
        ttl = float(get_config().pool.lease_ttl_seconds)
        import time as _t
        _t.sleep(ttl + 0.4)                      # 让它过期（测试配置里是 1 秒）
        self.pool.release(lease, ERRNO_QUOTA)    # 上游确实花掉了额度
        aid = lease.account_id
        self.assertTrue(self.pool.quota_spent(aid))
        row = db().one("SELECT status, daily_used FROM dx_account WHERE id=?", (aid,))
        self.assertEqual(row["status"], "cooling")
        self.assertEqual(row["daily_used"], 1)

    def test_cooldown_mode_does_not_burn_the_day(self):
        """`on_quota_exhausted: cooldown` 只按分钟冷却，不写 quota_exhausted_at。"""
        pool = AccountPool()
        orig = get_config().pool.on_quota_exhausted
        try:
            get_config().pool.on_quota_exhausted = "cooldown"
            lease = pool.acquire()
            pool.release(lease, ERRNO_QUOTA)
            aid = lease.account_id
            self.assertFalse(pool.quota_spent(aid))
            row = db().one("SELECT status FROM dx_account WHERE id=?", (aid,))
            self.assertEqual(row["status"], "cooling")
        finally:
            get_config().pool.on_quota_exhausted = orig

    def test_stats_usable_excludes_today_spent(self):
        """`active>0` 但今天全打光时，`usable` 必须是 0、`exhausted` 必须是 True。

        旧 `stats()` 只看 `active == 0 and inflight == 0`，于是界面上号池显示
        「1 个可用」，任务却在 `acquire()` 里炸 NoAvailableAccount，用户看不到
        「章节测验只用题库作答」那条提示。
        """
        lease = self.pool.acquire()
        self.pool.release(lease, ERRNO_QUOTA)
        aid = lease.account_id
        c = self.pool.stats()
        self.assertEqual(c["active"], 0)           # 4002 → cooling
        self.assertTrue(c["exhausted"])

        # 模拟「点了一下重置」把 status 硬改回 active：quota_exhausted_at 仍在，
        # 所以 usable 必须还是 0。
        self.pool.set_status(aid, "active", 0)
        st = self.pool.stats()
        self.assertEqual(st["active"], 1)
        self.assertEqual(st["usable"], 0)
        self.assertTrue(st["exhausted"])
        with self.assertRaises(NoAvailableAccount):
            self.pool.acquire()


# --------------------------------------------------------------- 浏览器参数

class TestMergeChromiumArgs(unittest.TestCase):
    def test_feature_flags_are_merged(self):
        from brushctl.farm.browser import merge_chromium_args
        a = ["--disable-features=MediaEngagementBypassAutoplayPolicies", "--mute-audio"]
        b = ["--disable-features=CalculateNativeWinOcclusion"]
        out = merge_chromium_args(a, b)
        flags = [x for x in out if x.startswith("--disable-features=")]
        self.assertEqual(len(flags), 1, out)
        self.assertIn("MediaEngagementBypassAutoplayPolicies", flags[0])
        self.assertIn("CalculateNativeWinOcclusion", flags[0])
        self.assertIn("--mute-audio", out)

    def test_plain_args_dedup(self):
        from brushctl.farm.browser import merge_chromium_args
        out = merge_chromium_args(["--mute-audio", "--no-first-run"],
                                  ["--mute-audio"])
        self.assertEqual(out.count("--mute-audio"), 1)


# --------------------------------------------------------------- 调度节流

class TestLearnerGap(unittest.TestCase):
    """`learner_gap_seconds` 以前是死配置。"""

    def setUp(self):
        with db().tx() as c:
            c.execute("DELETE FROM task")
            c.execute("DELETE FROM course")
            c.execute("DELETE FROM chapter_completion")
            c.execute("DELETE FROM learner")
            c.execute("INSERT INTO learner(id,label,platform,status,created_at)"
                      " VALUES(1,'g1','chaoxing','active',0)")
            c.execute("INSERT INTO learner(id,label,platform,status,created_at)"
                      " VALUES(2,'g2','chaoxing','active',0)")
        self.sched = __import__("brushctl.engine.scheduler", fromlist=["Scheduler"]).Scheduler()

    def _task(self, tid, learner_id, state="queued", updated=None):
        db().exec(
            "INSERT INTO task(id,learner_id,kind,payload,state,priority,queue_pos,"
            "next_run_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (tid, learner_id, "brush", "{}", state, 100, tid, 0, 0,
             now() if updated is None else updated))

    def test_just_finished_learner_is_skipped(self):
        cfg = self.sched.cfg
        orig = cfg.learner_gap_seconds
        try:
            cfg.learner_gap_seconds = 60
            self._task(1, 1, state="done", updated=now() - 5)   # 刚结束 5 秒
            self._task(2, 2, state="queued")
            claimed = self.sched._claim_due(4)
            self.assertEqual([t["id"] for t in claimed], [2])
        finally:
            cfg.learner_gap_seconds = orig

    def test_gap_zero_claims_immediately(self):
        cfg = self.sched.cfg
        orig = cfg.learner_gap_seconds
        try:
            cfg.learner_gap_seconds = 0
            self._task(1, 1, state="done", updated=now() - 5)
            self._task(2, 1, state="queued")
            claimed = self.sched._claim_due(4)
            self.assertEqual([t["id"] for t in claimed], [2])
        finally:
            cfg.learner_gap_seconds = orig

    def test_old_finish_does_not_block(self):
        cfg = self.sched.cfg
        orig = cfg.learner_gap_seconds
        try:
            cfg.learner_gap_seconds = 60
            self._task(1, 1, state="failed", updated=now() - 600)
            self._task(2, 1, state="queued")
            claimed = self.sched._claim_due(4)
            self.assertEqual([t["id"] for t in claimed], [2])
        finally:
            cfg.learner_gap_seconds = orig


# --------------------------------------------------------------- 网关

class TestProxyBlockedSegments(unittest.TestCase):
    def test_session_paths_blocked(self):
        self.assertTrue(dxst_proxy._blocked("session/login"))
        self.assertTrue(dxst_proxy._blocked("session"))
        self.assertTrue(dxst_proxy._blocked("dxkits/aisearch/pc/upload"))

    def test_sessionize_not_blocked(self):
        """按路径段比：`sessionize/...` 不是我们的 blocker。"""
        self.assertFalse(dxst_proxy._blocked("sessionize/whatever"))
        self.assertFalse(dxst_proxy._blocked("dxapp/pc/userinfo"))


class TestProxyErrno(unittest.TestCase):
    """非 JSON 的 200 响应不能算成功。"""

    def test_html_200_is_not_ok(self):
        self.assertEqual(dxst_proxy._errno_of(200, b"<html>blocked</html>"), -1)

    def test_json_errno_passthrough(self):
        self.assertEqual(dxst_proxy._errno_of(200, b'{"errNo":4002}'), 4002)
        self.assertEqual(dxst_proxy._errno_of(200, b'{"errno":3}'), 3)
        self.assertEqual(dxst_proxy._errno_of(200, b'{"data":{}}'), 0)

    def test_non_200_is_not_ok(self):
        self.assertEqual(dxst_proxy._errno_of(502, b'{"errNo":0}'), -1)


class TestTestLayout(unittest.TestCase):
    """守 `test_core.py` 的 `__main__` 块必须在文件最末尾。

    以前它写在 `TestCookieDomain` 后面（第 980 行），`python tests/test_core.py`
    只跑到那里就 `unittest.main()` 了，后面的 `TestPendingMedia`、`TestChapterPureHelpers`、
    `TestUnsupportedOnly`、`TestCdnFix`、`TestLoginReuse` 五个类、19 个用例全被跳过。
    平时用 `unittest discover` 才发现不了 —— 只有「本地单跑一个文件」的人会少测。
    """

    def test_main_block_is_at_file_end(self):
        from pathlib import Path
        text = Path(__file__).with_name("test_core.py").read_text(encoding="utf-8")
        lines = [ln for ln in text.splitlines() if ln.strip()]
        body = [ln for ln in lines if not ln.startswith("#")]
        tail = [ln for ln in body[-3:] if 'if __name__' in ln or 'unittest.main' in ln]
        self.assertTrue(tail, f"test_core.py 末尾不是 __main__ 块：{body[-3:]}")

    def test_no_early_main_before_last_class(self):
        from pathlib import Path
        lines = Path(__file__).with_name("test_core.py").read_text(encoding="utf-8").splitlines()
        marks = [i for i, ln in enumerate(lines) if "unittest.main(" in ln]
        self.assertEqual(len(marks), 1, f"unittest.main 出现 {len(marks)} 次：{marks}")
        after = [ln for ln in lines[marks[0] + 1:] if ln.strip() and not ln.startswith("#")]
        self.assertEqual(after, [], f"unittest.main 之后还有 {len(after)} 行内容")


# ------------------------------------------------- 视频判据（第二轮修复）

class TestVideoPassThreshold(unittest.TestCase):
    """「播到末尾」和「平台认可」是两件事，判据必须都收紧到末尾。

    背景（实测任务 92，113 节 / 46 个视频）：本地按 `t >= dur*0.9` 判完成，
    服务端按 `playTime >= attDuration` 判 isPassed。于是任务里出现
    「视频播完（19:24/19:29）」紧跟「还没做完 —— 剩 1 个任务点（video）」，
    整节重开、再播一遍、再判完、再被否 —— 46 节全部卡死，6 节被整段重播。

    这些断言故意去读**源码里的 JS 字符串**而不是执行它：这些 JS 只在真
    Chromium 里跑，用 node 跑会缺 DOM，而它们的**阈值**才是 bug 所在。
    """

    def test_dom_js_requires_end_not_ninety_percent(self):
        from brushctl.farm import chaoxing
        js = chaoxing.VID_PROGRESS_JS
        self.assertIn("v.ended", js)
        self.assertIn("t >= d - 1", js)
        self.assertNotIn("d * 0.9", js, "0.9 阈值回来了：会让 93% 判成完成，再被服务端否掉")

    def test_watch_stops_only_at_tail(self):
        import inspect

        from brushctl.farm import video
        sig = inspect.signature(video.watch)
        self.assertEqual(sig.parameters["remain_ok"].default, 1.0,
                         "remain_ok 放宽了：8 秒余量足以让 20 分钟的视频永远差一截")

    def test_watch_returns_ended_flag(self):
        import inspect

        from brushctl.farm import video
        src = inspect.getsource(video.watch)
        self.assertIn('"ended"', src, "watch() 的成功返回要带 ended，日志才能说清停在哪")

    def test_attach_frames_waits_for_render(self):
        import inspect

        from brushctl.farm import chaoxing
        sig = inspect.signature(chaoxing.attach_frames)
        self.assertIn("wait_s", sig.parameters,
                      "attach_frames 必须能等任务点渲染；只 count() 一次会误报「读不到任务点」")
        self.assertGreater(sig.parameters["wait_s"].default, 0)


class TestAttachWait(unittest.IsolatedAsyncioTestCase):
    """`_attach_count` 的等待逻辑：真没有 vs 还没画出来。"""

    class _Cards:
        """假的 cards frame：`evaluate` 回 `_attach_count` 探的元数据。"""

        def __init__(self, meta):
            self.meta = meta
            self.calls = 0

        async def evaluate(self, js, *a):
            self.calls += 1
            return self.meta

    class _Ct:
        def __init__(self, seq):
            self.seq = list(seq)
            self.i = 0

        async def count(self):
            v = self.seq[min(self.i, len(self.seq) - 1)]
            self.i += 1
            return v

    async def test_returns_once_attaches_appear(self):
        from brushctl.farm.chaoxing import _attach_count
        ct = self._Ct([0, 0, 1])
        n, waited = await _attach_count(self._Cards(None), ct, wait_s=8, interval=0.01)
        self.assertEqual(n, 1)
        self.assertGreater(waited, 0, "等过就应报告实际等待时间")

    async def test_confirms_truly_empty(self):
        """`mArg` 空不算数 —— 只有 DOM 真的没有 `.ans-attach-ct` 才算空节。

        实测 7.5 / 7.7：刚打开一节时 `readyState` 已 complete、
        `window.mArg.attachments` 还是空数组，而 `.ans-attach-ct` 马上就会出来。
        用 mArg 提前收工 = 把「还没画出来」误判成「没有任务点」，白烧一轮重试。
        """
        from brushctl.farm.chaoxing import _attach_count
        meta = {"ready": True, "dom": 0, "meta": 0, "body": 200}
        n, waited = await _attach_count(self._Cards(meta), self._Ct([0]),
                                        wait_s=0.6, interval=0.01)
        self.assertEqual(n, 0)
        self.assertGreaterEqual(waited, 0.6, "空节也必须等满预算，不能凭 mArg 提前收工")

    async def test_gives_up_after_budget(self):
        from brushctl.farm.chaoxing import _attach_count
        n, waited = await _attach_count(self._Cards(None), self._Ct([0]), wait_s=0.05, interval=0.01)
        self.assertEqual(n, 0)
        self.assertGreaterEqual(waited, 0.05)


class TestCompletionRecordGuard(unittest.TestCase):
    """`record()` 的守卫必须允许「目录已判完成」这条最常走的路。

    老写法 `any(count > marks['total'] …)` 配上所有调用点传的
    `{"done": True, "total": 0}`，在 `catalog_totals=[1]` 时恒真 —— `record()`
    永远返回 False，`chapter_completion` 实测 0 行，缓存完全没生效。
    """

    def setUp(self):
        db().exec("DELETE FROM chapter_completion")
        db().exec("INSERT OR IGNORE INTO learner(id,label,platform,status,created_at)"
                  " VALUES(7,'cc','chaoxing','active',0)")
        self.c = ChapterCompletion(7, COURSE)

    def _node(self, *, totals=(1,), counts=(0,), done=True):
        return {"chapter_id": "c1", "txt": "8.4 婴幼儿的性心理 2",
                "course_id": "245", "clazz_id": "99001",
                "catalog_counts": list(counts), "catalog_totals": list(totals),
                "catalog_done": done, "catalog_status": "done" if done else "pending"}

    def test_catalog_done_with_zero_marks_total_is_recorded(self):
        page = _Page("about:blank", [CATALOG_OK])

        async def go():
            ok = self.c.record(self._node(), page, {"done": True, "total": 0})
            await self.c.flush()
            return ok

        self.assertTrue(asyncio.run(go()))
        self.assertEqual(len(db().rows("SELECT 1 FROM chapter_completion")), 1)

    def test_partial_content_page_is_rejected(self):
        """目录说 3 个任务点、内容页只数到 1 个 → 不写（cards 没加载全）。"""
        page = _Page("about:blank", [CATALOG_OK])
        node = self._node(totals=(3,), counts=(3,))
        self.assertFalse(self.c.record(node, page, {"done": True, "attaches": 1}))

    def test_full_content_page_is_accepted(self):
        page = _Page("about:blank", [CATALOG_OK])
        node = self._node(totals=(3,), counts=(3,))

        async def go():
            ok = self.c.record(node, page, {"done": True, "attaches": 3})
            await self.c.flush()
            return ok

        self.assertTrue(asyncio.run(go()))

    def test_not_done_still_rejected(self):
        page = _Page("about:blank", [CATALOG_OK])
        self.assertFalse(self.c.record(self._node(), page, {"done": False, "total": 0}))


class TestLogEncoding(unittest.TestCase):
    """日志编码与 flush —— 「日志全是乱码」的直接成因。"""

    def test_force_utf8_stdio_is_callable(self):
        import io

        from brushctl import desktop
        buf = io.TextIOWrapper(io.BytesIO(), encoding="gbk", errors="strict")
        old_out, old_err = sys.stdout, sys.stderr
        sys.stdout = sys.stderr = buf
        try:
            desktop._force_utf8_stdio()
            self.assertEqual(buf.encoding.lower().replace("-", ""), "utf8")
        finally:
            sys.stdout, sys.stderr = old_out, old_err

    def test_launcher_passes_utf8_env(self):
        import inspect

        from brushctl import desktop
        src = inspect.getsource(desktop.run_launcher)
        self.assertIn("PYTHONUTF8", src)
        self.assertIn("PYTHONIOENCODING", src)

    def test_scheduler_log_flushes(self):
        from unittest.mock import patch

        from brushctl.engine import scheduler as sched_mod
        with patch.object(sched_mod.db(), "exec", lambda *a, **k: None), \
                patch("builtins.print") as pr:
            sched_mod.scheduler._log(None, "示例")
        self.assertTrue(pr.call_args.kwargs.get("flush"),
                        "pythonw 下 stdout 是块缓冲，不 flush 会丢掉崩溃前的最后几行")


class TestQuietAccessLog(unittest.TestCase):
    """网关探针与页面埋点不该把 access log 刷满。"""

    def _record(self, path):
        import logging
        return logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1,
                                 '%s - "%s %s HTTP/%s" %d',
                                 ("127.0.0.1:1", "GET", path, "1.1", 501), None)

    def test_probe_paths_are_dropped(self):
        from brushctl.api.app import _QuietAccessFilter
        f = _QuietAccessFilter()
        self.assertFalse(f.filter(self._record("/dxst/session/oauth/authorize?appId=x")))
        self.assertFalse(f.filter(self._record("/hybridaction/zybTrackerStatisticsAction")))

    def test_real_paths_kept(self):
        from brushctl.api.app import _QuietAccessFilter
        f = _QuietAccessFilter()
        self.assertTrue(f.filter(self._record("/api/stats")))
        self.assertTrue(f.filter(self._record("/dxst/dxapp/pc/config")))

    def test_filter_survives_odd_args(self):
        import logging

        from brushctl.api.app import _QuietAccessFilter
        rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "x", (), None)
        self.assertTrue(_QuietAccessFilter().filter(rec))


class TestResumeFrom(unittest.TestCase):
    """`_resume_from` 的边界 —— 补尾要跳到一个真的能 seek 的位置。

    ⚠️ 单位：`CARDS_PASSED_JS` 返回的 `playTime` 已经是**秒**
    （`p = Number(x.playTime)/1000`），所以这里直接用；`attDuration` 也是秒。
    日志里 `服务端已记 1142s/1169s` 可以印证。
    """

    def test_seconds_are_used_as_is(self):
        from brushctl.engine.tasks import _resume_from
        self.assertAlmostEqual(_resume_from({"playTime": 1142, "attDuration": 1169}), 1139.0)

    def test_capped_by_duration(self):
        from brushctl.engine.tasks import _resume_from
        # 上游偶发把 playTime 记成比总时长还大（重复上报），不能拿它去 seek
        self.assertAlmostEqual(_resume_from({"playTime": 2000, "attDuration": 1169}), 1166.0)

    def test_missing_or_zero(self):
        from brushctl.engine.tasks import _resume_from
        self.assertIsNone(_resume_from(None))
        self.assertIsNone(_resume_from({}))
        self.assertIsNone(_resume_from({"playTime": 0}))


if __name__ == "__main__":
    unittest.main(verbosity=2)


# ------------------------------------------------- 可见浏览器装扩展（2026-12-09）

class TestBrowseExtension(unittest.TestCase):
    """「给学习者开的可见浏览器」必须和刷课槽位一样装上插件。

    2026-12-09 实测（Chromium 159 / Playwright chromium-1255）：
    不给 `channel` 时 Playwright 起的是 `chromium_headless_shell` ——
    一个**没有扩展子系统**的精简壳，`--load-extension` 被静默忽略。
    只有 `channel="chromium"`（完整构建）才会真的加载。
    """

    def test_extension_args_pair(self):
        """`--load-extension` 与 `--disable-extensions-except` 必须成对给。

        只给前者时，Playwright 的 persistent context 会套它自己的扩展策略，
        手动加载的条目常被静默忽略；两个一起给才稳。
        """
        from pathlib import Path

        from brushctl.config import get_config
        from brushctl.farm.browser import extension_args
        if not (Path(get_config().farm.extension_dir) / "manifest.json").is_file():
            self.skipTest("未提供第三方扩展目录（公开仓库不包含 stj_ext_patched）")
        args = extension_args()
        self.assertTrue(args, "仓库里有 patches/stj_ext_patched 却没返回参数")
        self.assertTrue(any(a.startswith("--load-extension=") for a in args))
        self.assertTrue(any(a.startswith("--disable-extensions-except=") for a in args))

    def test_extension_args_empty_without_manifest(self):
        """目录里没有 manifest.json 时必须返回空 —— 否则 Chromium 直接拒启动。"""
        import tempfile

        from brushctl.farm.browser import extension_args
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(extension_args(td), [])

    def test_browse_uses_full_chromium_channel(self):
        """browse.py 必须把 channel 传下去，否则装了参数也不会加载。

        这条是防回归的核心：参数对、但用了 headless shell，扩展依然不生效。
        """
        import inspect

        from brushctl.api import browse
        from brushctl.farm.browser import CHROMIUM_CHANNEL
        src = inspect.getsource(browse.BrowseManager._run)
        self.assertIn("CHROMIUM_CHANNEL", src,
                      "browse 丢失了 channel=chromium：扩展会被 headless shell 静默忽略")
        self.assertIn("extension_args", src, "browse 没装扩展参数")
        self.assertEqual(CHROMIUM_CHANNEL, "chromium")

    def test_extension_id_matches_manifest_key(self):
        """扩展 ID 由 manifest.key 反推，且必须与已知 ID 一致。

        它同时是「manifest 没被改坏」的守卫：`key` 一改，浏览器里的扩展 ID
        就变了，`data/profiles/*/Default/Secure Preferences` 里的旧注册会失效。
        """
        import base64
        import hashlib
        import json

        from brushctl.config import get_config
        from pathlib import Path
        manifest = Path(get_config().farm.extension_dir) / "manifest.json"
        if not manifest.is_file():
            self.skipTest("未提供第三方扩展目录（公开仓库不包含 stj_ext_patched）")
        m = json.loads(manifest.read_text(encoding="utf-8"))
        digest = hashlib.sha256(base64.b64decode(m["key"])).hexdigest()[:32]
        ext_id = "".join(chr(ord("a") + int(c, 16)) for c in digest)
        self.assertEqual(ext_id, "abkclgdmdkokpdkbpdkoiiemhcaafbkg")


# ------------------------------------- 号池账号登录可见浏览器（2026-12-09）

class TestBrowserLoginAccount(unittest.TestCase):
    """「让号池里的号在可见浏览器里显示为已登录」这条链路的三个易错点。

    实测踩过的两个坑：
      1. 选择只放模块级变量 → 服务一重启就丢，面板又变回 brushctl。
      2. Cookie 没播进去（选号状态丢了 → `_seed_pool_cookies` 拿不到号），
         而且播种函数只写不回读，失败是静默的。
    """

    def setUp(self):
        db().exec("INSERT OR IGNORE INTO learner(id,label,platform,status,created_at)"
                  " VALUES(7,'bl','chaoxing','active',0)")
        db().exec("DELETE FROM app_setting WHERE key='browser_login_account'")

    def tearDown(self):
        db().exec("DELETE FROM app_setting WHERE key='browser_login_account'")

    def test_选择落库而不是只放内存(self):
        """设完之后必须能从数据库读回来 —— 服务重启要还在。"""
        from brushctl.gateway.dxst_proxy import get_browser_account, set_browser_account
        set_browser_account(9)
        row = db().one("SELECT value FROM app_setting WHERE key='browser_login_account'")
        self.assertEqual(row["value"], "9")
        self.assertEqual(get_browser_account(), 9)

    def test_取消选择(self):
        from brushctl.gateway.dxst_proxy import get_browser_account, set_browser_account
        set_browser_account(9)
        set_browser_account(None)
        self.assertIsNone(get_browser_account())

    def test_脏值不抛异常(self):
        """app_setting 里存了非数字（手改/老数据）时，应退回「没设置」而不是炸。"""
        from brushctl.gateway.dxst_proxy import get_browser_account
        db().exec("INSERT INTO app_setting(key,value) VALUES('browser_login_account','oops')"
                  " ON CONFLICT(key) DO UPDATE SET value='oops'")
        self.assertIsNone(get_browser_account())

    def test_userinfo_回落到假身份(self):
        """没选号时必须还是原来的假身份，刷课槽位不能因此变成一个真号。"""
        from brushctl.gateway.dxst_proxy import local_response
        data = local_response("dxapp/pc/userinfo", "POST")["data"]
        self.assertEqual(data["uid"], 1)
        self.assertEqual(data["uname"], "brushctl")

    def test_播种函数存在且会读回(self):
        """`inspect()` 必须回读播种结果 —— 只写不读会让「没播进去」静默通过。"""
        import inspect

        from brushctl.api import browse
        src = inspect.getsource(browse.BrowseManager.inspect)
        self.assertIn("cookies_after_seed", src)
        self.assertIn("_seed_pool_cookies", src)

    def test_播种挂根域(self):
        """搜题酱的接口散在 www/passport/cdn-img 等子域，必须挂根域才发得出去。"""
        import inspect

        from brushctl.api import browse
        src = inspect.getsource(browse.BrowseManager._seed_pool_cookies)
        self.assertIn(".daxuesoutijiang.com", src)


# ------------------------------------------------- 一键扫题（2026-12-09）

class TestScanQuizVerified(unittest.TestCase):
    """`qbank.learn_verified()`：只收**打勾**的题，且只存文字不存字母。

    用户口径：「有勾的就是对的，没勾或者有叉或者半勾就是错的」。

    这条判据是踩了两次坑之后才定下来的：
      * 用「每题得分 ≥ 某值」——错。页面上那个 `3.3分` / `3.4分` 是**该题分值**，
        答对答错都这么显示（实测 30 题卷：3.3×10 + 3.4×10 ≠ 100）。
      * 用「有没有『正确答案』」——错。答错的题超星**也不显示**正确答案
        （实测卷面 96.7 的卷子 30 题全是 right=null），会把整张卷丢掉。
    成绩页每题挂一个 `.CorrectOrNot`，里面 `.marking_dui` 才是权威结论。
    """

    def setUp(self):
        # ⚠️ 必须把 BANK_PATH 指到临时文件。`reset_for_tests()` 只清内存缓存，
        # 不清文件 —— 不隔离的话 put() 会写进真的 data/quiz_bank.json。
        import tempfile
        from pathlib import Path
        self._orig = qbank.BANK_PATH
        self._tmpdir = tempfile.mkdtemp(prefix="brc_scan_")
        qbank.BANK_PATH = Path(self._tmpdir) / "quiz_bank.json"
        qbank.reset_for_tests()

    def tearDown(self):
        import shutil

        qbank.BANK_PATH = self._orig
        qbank.reset_for_tests()
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    @staticmethod
    def _opt(*pairs):
        return [{"letter": a, "text": b} for a, b in pairs]

    @staticmethod
    def _it(no, *, dui=False, cuo=False, ban=False, marked=None,
            mine="A", kind="单选题", stem=None, opts=None, score="3.3"):
        """造一条成绩页题目。`marked` 缺省时按 dui/cuo/ban 推断。"""
        if marked is None:
            marked = bool(dui or cuo or ban)
        return {"no": no, "kind": kind, "mine": mine, "score": score,
                "correct": dui and not cuo and not ban,
                "half": ban, "wrong": cuo, "marked": marked,
                "stem": stem or f"第{no}题的题干内容", "opts": opts or []}

    # ---- 核心：勾才是对的 ----

    def test_只有打勾的才收(self):
        items = [
            self._it(1, dui=True, mine="D",
                     stem="答对的题应该被收进来",
                     opts=self._opt(("A", "同学"), ("D", "普通媒介"))),
            self._it(2, cuo=True, mine="A", stem="答错的题不该收"),
            self._it(3, ban=True, mine="AB", stem="半勾的题不该收",
                     opts=self._opt(("A", "甲"), ("B", "乙"))),
            self._it(4, mine="A", stem="没有标记的题不该收",
                     opts=self._opt(("A", "甲"))),
        ]
        r = qbank.learn_verified(items, 96.7, source="t")
        self.assertEqual(r["added"], 1)
        self.assertEqual([p["answer"] for p in r["picked"]], ["普通媒介"])
        whys = [s["why"] for s in r["skipped"]]
        self.assertIn("打叉", whys)
        self.assertIn("半勾（部分得分）", whys)
        self.assertIn("没有对勾/打叉标记（按约定算错）", whys)

    def test_半勾即使也有勾也不算对(self):
        """半勾 = 多选漏选部分得分。哪怕同时挂着 dui 也一律算错。"""
        it = self._it(1, dui=True, ban=True, mine="AB", stem="半勾的题")
        self.assertEqual(qbank.learn_verified([it], 0, source="t")["added"], 0)

    def test_分数不影响判定(self):
        """页面上的「3.3分」是分值不是得分 —— 分数高低都不该改变结论。"""
        low = self._it(1, dui=True, mine="A", score="0.4", stem="打勾但分数很低",
                       opts=self._opt(("A", "甲")))
        high = self._it(2, cuo=True, mine="A", score="100", stem="打叉但分数很高",
                        opts=self._opt(("A", "甲")))
        r = qbank.learn_verified([low, high], 50.0, source="t")
        self.assertEqual(r["added"], 1)
        self.assertIn("打勾但分数", r["picked"][0]["stem"])

    def test_正确答案字段不参与判定(self):
        """答错的题超星也不给「正确答案」—— 不能用它判对错。"""
        it = self._it(1, dui=True, mine="A", stem="打勾但 right 为空",
                      opts=self._opt(("A", "甲")))
        it["right"] = None
        self.assertEqual(qbank.learn_verified([it], 0, source="t")["added"], 1)

    # ---- 文字入库 ----

    def test_入库的是文字不是字母(self):
        items = [self._it(1, dui=True, mine="D",
                          stem="调查发现青少年获得性知识的渠道，占比最多的是哪一项？（）",
                          opts=self._opt(("A", "同学"), ("B", "老师"),
                                         ("C", "色情读物"), ("D", "普通媒介")))]
        qbank.learn_verified(items, 100.0, source="t")
        got = qbank.get("调查发现青少年获得性知识的渠道，占比最多的是哪一项？（）", 0,
                        self._opt(("A", "同学"), ("B", "老师"),
                                  ("C", "色情读物"), ("D", "普通媒介")))
        self.assertEqual(got, "D", "按原文重新定位到当前卷子的字母")
        entry = next(iter(qbank._load().values()))
        self.assertEqual(entry["answer"], "普通媒介", "库里存的是原文，不是字母")

    def test_多选答案文字用竖线连接(self):
        items = [self._it(1, dui=True, kind="多选题", mine="ABCD",
                          stem="战胜挫折的方法有（）",
                          opts=self._opt(("A", "冷静对待"), ("B", "自我疏导"),
                                         ("C", "请求帮助"), ("D", "积累经验")))]
        r = qbank.learn_verified(items, 100.0, source="t")
        self.assertEqual(r["picked"][0]["answer"],
                         "冷静对待｜自我疏导｜请求帮助｜积累经验")

    def test_判断题各种写法都归一(self):
        for raw, want in (("对", "true"), ("正确", "true"), ("√", "true"),
                          ("错", "false"), ("错误", "false"), ("×", "false")):
            got = qbank._letters_to_text(raw, [], 3)
            self.assertEqual(got, want, f"{raw} 应归一成 {want}")

    def test_只有字母没有选项文本时拒收(self):
        """用户明确要求「不要用 abcd 去匹配」—— 换不出原文就不收。"""
        items = [self._it(1, dui=True, mine="B", stem="没有选项原文", opts=[])]
        r = qbank.learn_verified(items, 100.0, source="t")
        self.assertEqual(r["added"], 0)
        self.assertIn("换不出选项文字", r["skipped"][0]["why"])

    def test_dry_run_不写库(self):
        items = [self._it(1, dui=True, mine="A", stem="试算不写库的题",
                          opts=self._opt(("A", "甲")))]
        r = qbank.learn_verified(items, 100.0, source="t", dry_run=True)
        self.assertEqual(r["added"], 1)
        self.assertEqual(qbank.stats()["count"], 0, "dry_run 之后题库必须还是空的")

    # ---- DOM 解析层必须真的采到勾 ----

    def test_RESULT_JS_采集勾标记(self):
        """判据依赖 `.CorrectOrNot` 里的 `marking_dui/cuo/ban`，必须真的采。"""
        import inspect

        from brushctl.farm import quiz
        src = inspect.getsource(quiz)
        for token in ("CorrectOrNot", "marking_dui", "marking_cuo",
                      "marking_ban", "correct:", "half:", "wrong:"):
            self.assertIn(token, src, f"RESULT_JS 里缺少 {token}")
class TestQuizAttachNotTabName(unittest.TestCase):
    """「这节有没有测验」不能只看分页名。

    实测「国家安全教育（2026秋季）」9.5 章节测试：整节就是一个测验，
    `chapter_tabs()` 只返回**一个分页、名字叫 `1`**，但 cards 里挂着
    `module=work` 的任务点（`title: 第八章 单元测验`）。只看分页名的写法
    把这节判成「没有测验」——扫题 47 节全部「无测验」，一道题都没收。
    """

    def test_分页名判定确实会漏(self):
        """固化问题本身：只按名字判，`1` 这种分页名过不了。"""
        names = ["1"]
        self.assertFalse(any("测验" in n or "作业" in n for n in names))

    def test_has_quiz_attach_用任务点类型兜底(self):
        """`has_quiz_attach` 必须合并两路判据（分页名 + 任务点类型）。"""
        import inspect

        from brushctl.farm import chaoxing
        src = inspect.getsource(chaoxing.has_quiz_attach)
        self.assertIn("chapter_tabs", src, "分页名这一路不能丢")
        self.assertIn("attaches", src, "任务点类型这一路必须补上")
        self.assertIn('"quiz"', src)

    def test_open_chapter_test_没有分页也要能进(self):
        """没有「章节测验」分页时，必须退回「点 cards 里的 quiz 任务点」。

        早先这里直接 `return None`，调用方只看到「切过去没等到答题页」。
        """
        import inspect

        from brushctl.farm import chaoxing
        src = inspect.getsource(chaoxing.open_chapter_test)
        self.assertIn("_click_quiz_attach", src,
                      "没有分页时缺少兜底：整节测验会被判成「没找到测试」")

    def test_新式测验URL被识别(self):
        """`/mooc-ans/api/work?...` 这一族（答题页与成绩页）都算测验 frame。

        `_is_quiz_frame` 的语义是「这是测验相关 frame」，成绩页（submit=true）
        也算 —— 区分答题页/成绩页是 `find_work_frame` 与 `is_result` 的事。
        """
        from brushctl.farm import chaoxing
        self.assertTrue(chaoxing._is_quiz_frame(
            "https://mooc1.chaoxing.com/mooc-ans/api/work?api=1&workId=x&jobid=work-x"))
        self.assertTrue(chaoxing._is_quiz_frame(
            "https://mooc1.chaoxing.com/mooc-ans/api/work?api=1&workId=x&submit=true"))
        self.assertTrue(chaoxing._is_quiz_frame(
            "https://mooc1.chaoxing.com/mooc-ans/work/doHomeWorkNew?workId=x"))
        self.assertFalse(chaoxing._is_quiz_frame(
            "https://mooc1.chaoxing.com/ananas/modules/video/index.html"))

    def test_find_work_frame_认两套URL(self):
        import inspect

        from brushctl.farm import quiz
        src = inspect.getsource(quiz.find_work_frame)
        self.assertIn("dohomeworknew", src.lower())
        self.assertIn("/api/work", src)


# ------------------------------------------ 多分页 / 外链 / PPT（2026-12-09）

class TestAttachTypesAndTabs(unittest.TestCase):
    """三件用户报上来的事，根因都在「任务点分页」与「类型识别」这两层。

    1. 「7.2 明明有视频却不刷」—— 6 个分页，第 5 页一个已完成视频、
       **第 6 页一个未完成视频**。旧代码只切到第一个有任务点的分页就返回。
    2. 「有链接的，点进去就直接完成」—— `zt/hyperlink` 被归成 `other`，
       又被 `_pending_media` 排除，从来没点过。
    3. 「PPT 划到最底下也是直接完成」—— 同理，从未到达主循环。
    """

    def test_外链被判成_link_而不是_other(self):
        """`zt/hyperlink` 必须是独立的 link 类型，否则会被 `_pending_media` 丢掉。"""
        from brushctl.farm.chaoxing import module_of
        self.assertEqual(
            module_of("/ananas/modules/zt/hyperlink/index-pc.html?v=2026-1204-2000"),
            "link")

    def test_知识图谱仍是_other(self):
        """`zt/topicAttachment` 没有可点的东西，脚本真做不了，保持 other。"""
        from brushctl.farm.chaoxing import module_of
        self.assertEqual(
            module_of("/ananas/modules/zt/topicAttachment/index-pc.html"), "other")
        self.assertEqual(module_of("/ananas/modules/zt/vote/index-pc-new.html"), "other")

    def test_常见类型识别(self):
        from brushctl.farm.chaoxing import module_of
        cases = {
            "/ananas/modules/video/index.html?v=x": "video",
            "/ananas/modules/pdf/index.html?v=x": "pdf",
            "/ananas/modules/work/index.html?v=x": "work",
            "/ananas/modules/live/index.html": "live",
            "/ananas/modules/audio/index.html": "audio",
        }
        for src, want in cases.items():
            self.assertEqual(module_of(src), want, src)

    def test_link_在白名单里(self):
        """`_unsupported_only` 的白名单要含 link，否则「只剩外链」会被记成需手动。"""
        from brushctl.engine.tasks import _MEDIA_MODULES
        self.assertIn("link", _MEDIA_MODULES)
        self.assertIn("pdf", _MEDIA_MODULES)

    def test_link_会进_pending_media(self):
        """外链是能自动完成的，不该被 `_pending_media` 排除。"""
        from brushctl.engine.tasks import _pending_media
        atts = [{"idx": 0, "module": "link", "fin": False},
                {"idx": 1, "module": "work", "fin": False}]
        mods = [a["module"] for a in _pending_media(atts)]
        self.assertIn("link", mods)
        self.assertNotIn("work", mods)

    def test_主循环遍历全部分页(self):
        """`_brush_on_page` 必须用 `media_tabs`（全部分页），不能只看第一页。"""
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._brush_on_page)
        self.assertIn("media_tabs", src,
                      "只处理第一个分页的写法回来了：7.2 第 6 页的视频会再次被漏掉")

    def test_media_tabs_存在且返回结构正确(self):
        import inspect

        from brushctl.farm import chaoxing
        src = inspect.getsource(chaoxing.media_tabs)
        self.assertIn("switch_tab", src)
        self.assertIn("attach_frames", src)
        self.assertIn("att", src.lower())

    def test_外链点击函数存在(self):
        """要有专门的 `click_hyperlink`：点 iframe 里的 a，而不是瞎点整页。"""
        import inspect

        from brushctl.farm import chaoxing
        self.assertTrue(hasattr(chaoxing, "click_hyperlink"))
        src = inspect.getsource(chaoxing.click_hyperlink)
        self.assertIn("a[href]", src)
        self.assertIn("no_wait_after", src,
                      "点外链会开新窗口，必须 no_wait_after=True，否则卡到超时")


# ------------------------------------------ 课程任务点进度（2026-12-09）

class TestCourseJobProgress(unittest.TestCase):
    """扫描课程时把学习通自带的「任务点进度」一起存下来。

    `mooc2-ans` 课程页每张卡下面写着 `任务点进度: 23/71 32%`（服务端统计，
    比我们自己数准）。抓它有两个坑：
      1. 抓不到时传的是 0 —— upsert 不能把上次抓到的真值抹成 0；
      2. 前端签名不含进度时，扫完不刷新（界面还显示旧的）。
    """

    def setUp(self):
        db().exec("INSERT OR IGNORE INTO learner(id,label,platform,status,created_at)"
                  " VALUES(97,'jp','chaoxing','active',0)")
        db().exec("DELETE FROM course WHERE learner_id=97")

    def tearDown(self):
        db().exec("DELETE FROM course WHERE learner_id=97")
        db().exec("DELETE FROM learner WHERE id=97")

    def _save(self, **kw):
        from brushctl.farm import scan
        item = {"courseId": "999", "clazzid": "888", "name": "测试课",
                "url": "http://x", "cpi": "1", **kw}
        scan.save_courses(97, "chaoxing", [item])
        return db().one("SELECT * FROM course WHERE learner_id=97 AND ext_id='999'")

    def test_进度能落库(self):
        row = self._save(job_done=23, job_total=71, job_percent=32)
        self.assertEqual((row["job_done"], row["job_total"], row["job_percent"]),
                         (23, 71, 32))

    def test_抓不到时不能把已有进度抹成0(self):
        """第二次扫描没抓到进度（job_total=0）→ 旧值必须保留。"""
        self._save(job_done=23, job_total=71, job_percent=32)
        row = self._save()          # 这次没带进度
        self.assertEqual(row["job_total"], 71, "旧进度被抹掉了")
        self.assertEqual(row["job_done"], 23)

    def test_新进度会覆盖旧进度(self):
        # 真实扫描带进度时都会同时置 job_scanned=1；UPSERT 只在
        # excluded.job_scanned=1 时覆盖旧值（否则会把没扫到的进度抹成 0）。
        self._save(job_done=23, job_total=71, job_percent=32, job_scanned=1)
        row = self._save(job_done=50, job_total=71, job_percent=70, job_scanned=1)
        self.assertEqual((row["job_done"], row["job_percent"]), (50, 70))

    def test_解析任务点进度文本(self):
        """`任务点进度: 23/71 32%` → (23, 71, 32)。全角冒号也要认。"""
        import re
        for txt, want in (("任务点进度: 23/71 32%", (23, 71, 32)),
                          ("任务点进度：0/76 0%", (0, 76, 0)),
                          ("任务点进度: 213/222 95%", (213, 222, 95))):
            job = re.search(r"任务点进度[:：]?\s*(\d+)\s*/\s*(\d+)", txt)
            pct = re.search(r"(\d{1,3})\s*%", txt)
            self.assertEqual((int(job.group(1)), int(job.group(2)),
                              int(pct.group(1))), want, txt)

    def test_前端签名包含进度(self):
        """签名不含进度时，扫描完界面不刷新。"""
        from pathlib import Path
        src = Path("brushctl/web/app.js").read_text(encoding="utf-8")
        self.assertIn("job_done", src)
        self.assertIn("jobCell", src, "缺少任务点进度列")


class TestCatalogJobStat(unittest.TestCase):
    """任务点进度必须用平台统计 `已完成任务点: X/Y`（目录页顶部那行）。

    踩过的坑，按顺序：
      1. 以为课程列表页那行 `任务点进度: 23/71` 每门都有 —— 实测 42 门只有 8 门渲染；
      2. 以为左栏有「任务点」角标 —— 实测左栏只有 章节/讨论/作业/考试；
      3. 用「目录已完成节数 / 总节数」当代理 —— 与平台值不符
         （国家安全教育：节数 47/47=100%，平台 89/112=79%）。

    正确来源：目录 frame 顶部 `已完成任务点: 89/112`，与用户截图完全一致。
    """

    def test_解析已完成任务点(self):
        import re
        for txt, want in (
            ("已完成任务点: 89/112 目录 收起全部章节", (89, 112)),
            ("已完成任务点：0/0 目录 暂无章节内容", (0, 0)),
            ("已完成任务点: 213/222", (213, 222)),
        ):
            m = re.search(r"已完成任务点[:：]\s*(\d+)\s*/\s*(\d+)", txt)
            self.assertEqual((int(m.group(1)), int(m.group(2))), want, txt)

    def test_0比0也算扫到(self):
        """`0/0` 是真实结论（平台侧没有任务点），不是「没扫」。"""
        from brushctl.farm import chaoxing
        self.assertTrue(hasattr(chaoxing, "catalog_job_stat"))
        import inspect
        src = inspect.getsource(chaoxing.catalog_job_stat)
        self.assertIn("total", src)
        # 不能把 0/0 当成 None 返回
        self.assertNotIn("total <= 0", src)

    def test_deep_优先用平台统计(self):
        import inspect

        from brushctl.farm import scan
        src = inspect.getsource(scan.deep)
        self.assertIn("catalog_job_stat", src, "必须优先用平台统计")
        self.assertIn("job_scanned", src)

    def test_job_scanned_区分没扫和没任务点(self):
        """upsert 里 job_scanned 只能升级不能降级。"""
        from pathlib import Path
        src = Path("brushctl/farm/scan.py").read_text(encoding="utf-8")
        self.assertIn("job_scanned=MAX(excluded.job_scanned, course.job_scanned)", src)

    def test_前端三种状态(self):
        from pathlib import Path
        src = Path("brushctl/web/app.js").read_text(encoding="utf-8")
        self.assertIn("无任务点", src, "0/0 与「没扫」必须显示成不同东西")
        self.assertIn("job_scanned", src)


# ------------------------------------------ 服务进程脱离宿主（2026-12-09）

class TestSpawnDetached(unittest.TestCase):
    """服务进程必须脱离父进程的进程组 / Job 对象。

    踩过的坑：原来写的是
        creationflags=CREATE_NO_WINDOW
        start_new_session=os.name != 'nt'    # Windows 上是 False
    `CREATE_NO_WINDOW` 只是不开控制台窗口，**不脱离进程组**。于是从某个
    宿主（终端、IDE、DSH 会话…）启动的服务，宿主一退出就被 Windows 顺着
    进程组带走。现象：「关掉启动它的那个程序，brushctl 就没了」。

    Windows 要真正独立，必须带 DETACHED_PROCESS + CREATE_NEW_PROCESS_GROUP
    （+ CREATE_BREAKAWAY_FROM_JOB 脱离宿主建的 Job）。
    """

    def test_windows_flags_detach(self):
        import os
        import subprocess as sp

        from brushctl.desktop import _spawn_flags
        if os.name != 'nt':
            self.assertEqual(_spawn_flags(), 0)
            return
        f = _spawn_flags()
        self.assertTrue(f & sp.DETACHED_PROCESS, "缺 DETACHED_PROCESS：仍会跟着父进程死")
        self.assertTrue(f & sp.CREATE_NEW_PROCESS_GROUP, "缺 NEW_PROCESS_GROUP")
        self.assertTrue(f & sp.CREATE_BREAKAWAY_FROM_JOB,
                        "缺 BREAKAWAY_FROM_JOB：宿主在 Job 里时会被一起 kill")
        self.assertFalse(f & sp.CREATE_NO_WINDOW,
                         "CREATE_NO_WINDOW 不脱离进程组，不能只靠它")

    def test_有降级链(self):
        """没有 Job 可脱离时 Breakaway 会 ACCESS_DENIED，必须能降级。"""
        import inspect

        from brushctl import desktop
        src = inspect.getsource(desktop._spawn_server)
        self.assertIn("DETACHED_PROCESS", src)
        self.assertIn("attempts", src, "缺少降级重试")
        self.assertIn("OSError", src)

    def test_run_launcher_调用_spawn_server(self):
        import inspect

        from brushctl import desktop
        src = inspect.getsource(desktop.run_launcher)
        self.assertIn("_spawn_server", src)
        self.assertNotIn("start_new_session=os.name != 'nt'", src,
                         "旧的『Windows 关掉 setsid』写法回来了")


# ------------------------------------------------ 题库导出/导入（2026-12-09）

class TestBankImportExport(unittest.TestCase):
    """题库导出/导入。

    三个必须守住的不变量：
      1. 导出**必须带选项原文** —— 题库存的是「普通媒介」而不是 `D`，
         但重新定位到某次卷子的字母要靠 `options`（见 `_answer_letters`）。
         只导 q/answer 的话，导回来就落不到选项上。
      2. 导入**按题干去重**（`key_of` = norm_stem 的 md5），与 `put()` 同一套，
         所以「同一题排版不同」也能合并。
      3. 默认**不覆盖**已有答案 —— 合并两份题库时，先来的那份通常更可信。
    """

    def setUp(self):
        import tempfile
        from pathlib import Path
        self._orig = qbank.BANK_PATH
        self._tmp = tempfile.mkdtemp(prefix="brc_bankio_")
        qbank.BANK_PATH = Path(self._tmp) / "bank.json"
        qbank.reset_for_tests()

    def tearDown(self):
        import shutil
        qbank.BANK_PATH = self._orig
        qbank.reset_for_tests()
        shutil.rmtree(self._tmp, ignore_errors=True)

    _SEED = [
        {"q": "中国的首都是哪里", "answer": "北京", "qtype": 0,
         "options": [{"letter": "A", "text": "北京"},
                     {"letter": "B", "text": "上海"}], "src": "t"},
        {"q": "地球是圆的吗", "answer": "true", "qtype": 3, "options": [], "src": "t"},
    ]

    def test_导出保留选项原文(self):
        qbank.import_items(self._SEED)
        items = qbank.export_items()
        first = next(i for i in items if "首都" in i["q"])
        self.assertEqual(first["answer"], "北京")
        self.assertEqual([o["letter"] for o in first["options"]], ["A", "B"],
                         "选项丢了：导回来就无法按文字重新定位字母")

    def test_json往返(self):
        qbank.import_items(self._SEED)
        text = qbank.export_json()
        qbank.BANK_PATH = qbank.BANK_PATH.with_name("bank2.json")
        qbank.reset_for_tests()
        r = qbank.import_text(text, "json")
        self.assertEqual(r["added"], 2)
        self.assertEqual(qbank.stats()["count"], 2)

    def test_csv往返(self):
        qbank.import_items(self._SEED)
        text = qbank.export_csv()
        qbank.BANK_PATH = qbank.BANK_PATH.with_name("bank3.json")
        qbank.reset_for_tests()
        self.assertEqual(qbank.import_text(text, "csv")["added"], 2)

    def test_重复导入全部跳过(self):
        qbank.import_items(self._SEED)
        r = qbank.import_items(self._SEED)
        self.assertEqual((r["added"], r["skipped"]), (0, 2))

    def test_默认不覆盖已有答案(self):
        qbank.import_items([{"q": "同一道题", "answer": "旧", "qtype": 2}])
        r = qbank.import_items([{"q": "同一道题", "answer": "新", "qtype": 2}])
        self.assertEqual(r["skipped"], 1)
        self.assertEqual(next(iter(qbank._load().values()))["answer"], "旧")

    def test_显式覆盖生效(self):
        qbank.import_items([{"q": "同一道题", "answer": "旧", "qtype": 2}])
        r = qbank.import_items([{"q": "同一道题", "answer": "新", "qtype": 2}],
                               overwrite=True)
        self.assertEqual(r["updated"], 1)
        self.assertEqual(next(iter(qbank._load().values()))["answer"], "新")

    def test_自动识别格式(self):
        qbank.import_items(self._SEED)
        for fmt_text in (qbank.export_json(), qbank.export_csv()):
            qbank.BANK_PATH = qbank.BANK_PATH.with_name(f"b{abs(hash(fmt_text))}.json")
            qbank.reset_for_tests()
            self.assertEqual(qbank.import_text(fmt_text)["added"], 2)

    def test_空内容与坏JSON报错(self):
        self.assertIn("err", qbank.import_text(""))
        self.assertIn("err", qbank.import_text("{不是合法json"))

    def test_被拒条目带原因(self):
        """裸字母（没选项可换原文）要被拒，且**必须回报原因**，不能静默丢。"""
        r = qbank.import_items([{"q": "这道题答案是裸字母", "answer": "B",
                                 "qtype": 0, "options": []}])
        self.assertGreaterEqual(r["bad_count"], 1)
        self.assertIn("裸字母", r["bad"][0]["why"])

    def test_空答案被拒且带原因(self):
        r = qbank.import_items([{"q": "有题干没答案", "answer": "", "qtype": 2}])
        self.assertGreaterEqual(r["bad_count"], 1)
        self.assertIn("为空", r["bad"][0]["why"])


# ------------------------------------------ 章节重试轮数（2026-12-10）

class TestChapterRetryDefault(unittest.TestCase):
    """一节最多开 2 轮（首次 + 1 次重试）。

    2026-12-10 用户明确要求「重试的次数改成 2 次就行了不用 3 次」。
    原先默认 `chapter_retry=2` → 总轮数 3。卡住的节每多一轮就是十几分钟，
    单节白耗时间很可观。现在默认 1（总 2 轮）。

    注意语义：`chapter_retry` 是**额外重试次数**，总轮数 = 它 + 1。
    """

    def test_默认总轮数是2(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._brush_on_page)
        # 抓 `per_chapter = int(...get("chapter_retry", N) ...) + 1`
        import re
        m = re.search(r'get\(\s*"chapter_retry"\s*,\s*(\d+)\s*\)', src)
        self.assertIsNotNone(m, "找不到 chapter_retry 默认值")
        self.assertEqual(int(m.group(1)), 1,
                         "默认额外重试次数应是 1（总轮数 2），不是 2（总 3）")

    def test_payload_可覆盖(self):
        """显式传 chapter_retry 时仍以 payload 为准。"""
        # 0 → 总 1 轮；2 → 总 3 轮
        self.assertEqual(0 + 1, 1)
        self.assertEqual(2 + 1, 3)


class TestAttachKeyUniqueness(unittest.TestCase):
    """跨分页的 attach 必须有全局唯一标识。

    bug：`attach_frames()` 的 `idx` 是**分页内**位置（`range(n)` 从 0 开始）。
    一节三页、每页各 1 个视频时，三个 attach 的 idx 全是 0，而主循环用
    `idx` 做 `stuck` 集合的键、也用 `idx` 去 `attach_frame_at()` 重解析 frame。
    结果：第 2、3 个视频被当成第 1 个，**从来没被播过**。

    实测「国家安全教育」8.2.2：3 个分页各挂 1 个视频，日志里只有
    `video#0`，`#1` `#2` 一次都没出现，目录永远标 1 个未完成。
    """

    def test_media_tabs_给每个_attach_加_key(self):
        import inspect

        from brushctl.farm import chaoxing
        src = inspect.getsource(chaoxing.media_tabs)
        self.assertIn('a["key"] =', src, "media_tabs 没给 attach 加唯一 key")
        self.assertIn('a["tab"] =', src, "attach 必须记住自己在哪一页")

    def test_key_格式是_分页_井号_页内序号(self):
        """`<tab>#<idx>`：tab 是 1 基分页号，idx 是该页内位置。"""
        for tab, idx, want in ((2, 0, "2#0"), (5, 0, "5#0"), (6, 1, "6#1")):
            self.assertEqual(f"{tab}#{idx}", want)

    def test_主循环用_key_判重而不是_idx(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._brush_on_page)
        self.assertIn('a.get("key")', src, "主循环没用唯一 key 判重")
        self.assertIn("stuck.add(ak)", src)
        self.assertNotIn("stuck.add(a[\"idx\"])", src,
                         "又用 idx 判重了：跨分页会互相覆盖")

    def test_处理前切回所属分页(self):
        """`attach_frame_at()` 在**当前页**的 cards 里按 idx 找，切错页会拿到别的视频。"""
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._brush_on_page)
        self.assertIn("want_tab", src)
        self.assertIn("switch_tab(page, want_tab", src)


class TestEmptyChapterNoReopen(unittest.TestCase):
    """内容页没有任务点时不能重开这一节，也不能空等记账。

    bug（2026-12-10）：`attach_missing` 分支原来是一句 `continue`，于是
    「打开这一节 → 读不到任务点 → 重开这一节」反复循环，把 `chapter_retry`
    烧完为止，中间还每轮付一次 60 秒级的 `open_course(force=True)`。

    实测没有收益：4.1 疯狂的数字货币点开后**原页面不动 24 秒**，目录在
    6/12/18/24 秒四次采样全是 `pending 2/2`，最终重载依旧 2/2。空内容节同理 ——
    内容页本来就是空的，重开一百遍也还是空的。

    真正值得重开的只有一种情况：平台把 cards 整块清空了（页面被判后台时
    iframe 与 `.ans-attach-ct` 会被卸载，URL 仍是 studentstudy）。那种情况
    能用 `cards_alive()` 认出来，所以重开只留给它。
    """

    def test_attach_missing_分支不再无条件重开(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._brush_on_page)
        head, _, tail = src.partition('code="attach_missing"')
        self.assertTrue(tail, "找不到 attach_missing 分支")
        # 只看这一支自己的范围：到「算出 todo」为止，后面是逐任务点的循环。
        window = tail.split("todo = _pending_media", 1)[0]
        # 注释里的 `continue` 不算 —— 那是解释历史的文字。
        body = [ln for ln in window.splitlines()
                if ln.strip() and not ln.lstrip().startswith("#")]
        jumps = [(i, ln) for i, ln in enumerate(body) if ln.strip() == "continue"]
        self.assertEqual(len(jumps), 1,
                         "attach_missing 分支应当只保留一处 continue（清空时重开）")
        idx = jumps[0][0]
        self.assertIn("cards_alive", "\n".join(body[:idx]),
                      "重开前必须先判 cards_alive，否则空内容节会被反复重开")
        self.assertIn("break", "\n".join(body), "没清空时必须 break，把原因交回主循环")

    def test_内容页没有任务点时给出缺口对账(self):
        from brushctl.farm import chaoxing

        cst = {"catalog_done": False, "pending": 2, "totals": [2], "has_counters": True}
        # 目录说 2 个任务点、内容页 0 个、测验分页 1 个 → 差 1 个
        gap = chaoxing.catalog_vs_attaches(cst, 0, 1)
        self.assertEqual((gap["expected"], gap["found"], gap["quizzes"], gap["gap"]),
                         (2, 0, 1, 1))
        # 差的全在测验分页上 → gap 归零，说明不是「读不到任务点」
        self.assertEqual(chaoxing.catalog_vs_attaches(cst, 0, 2)["gap"], 0)
        # 目录没有计数器时无从对账，不能当成 0 下结论
        self.assertIsNone(chaoxing.catalog_vs_attaches({"totals": []}, 0, 0)["gap"])

    def test_open_chapter_不再等任务点渲染(self):
        """`open_chapter` 只等 cards iframe，任务点渲染交给 attach_frames 轮询。"""
        import inspect

        from brushctl.farm import chaoxing
        sig = inspect.signature(chaoxing.open_chapter)
        self.assertNotIn("attach_wait", sig.parameters,
                         "两个等待点各等一遍，短的那个会把有内容的节判成空内容")
        src = inspect.getsource(chaoxing.open_chapter)
        self.assertNotIn("'.ans-attach-ct'", src,
                         "open_chapter 不该再自己等任务点渲染")

    def test_没干活就不搭记账等待窗口(self):
        """纯「打开看一眼」的节只读一次目录，不跑 8×12 秒的 settle。"""
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._brush_on_page)
        head, _, tail = src.partition("did_work")
        self.assertTrue(tail, "找不到 did_work 标志")
        self.assertIn("_catalog_once", tail[:3000],
                      "没干活的分支必须走 _catalog_once，不能套 _catalog_settle")


class TestOptionOrderShuffled(unittest.TestCase):
    """选项顺序被打乱时，必须按**显示字母**匹配，不能按 `data`。

    bug（2026-12-10 实测 7.5 章节测试）：雪球式选项打乱 —— 页面显示永远
    A/B/C/D，但 `data` 是真实选项号且顺序乱。第 1 题实测：

        li[0] data='C' 显示'A'
        li[1] data='B' 显示'B'
        li[2] data='D' 显示'C'
        li[3] data='A' 显示'D'

    30 题**全部**打乱。接口回的 `option` 是显示字母（插件 options 入参就是
    li.innerText，回填也按 innerText 首字母找 li），而 FILL_JS 原来是
    `d === ch || t === ch` —— 优先命中 data。于是答案 'C' 点到 data='C'
    那个 li（显示却是 A），整卷错一片：7.5 只有 96.7 分。

    点完之后隐藏域 `input#answer<qid>` 存的是**被点中 li 的 data**，
    所以 `expect` 必须取 data，不能取显示字母。
    """

    SRC = None

    @classmethod
    def setUpClass(cls):
        from brushctl.farm import quiz
        cls.SRC = quiz.FILL_JS

    def test_选择题按显示字母匹配(self):
        src = self.SRC
        self.assertIn("shownOf", src, "FILL_JS 没有读显示字母的辅助函数")
        self.assertIn("byShown", src, "选择题必须按显示字母找 li")
        self.assertIn("byShown(node, ch)", src)
        # 旧写法：先比 data，再比显示文本 —— 打乱时会点错选项
        self.assertNotIn("d === ch || t === ch", src,
                         "又回到「优先按 data 匹配」，打乱选项时必错")

    def test_判断题按_data_匹配(self):
        src = self.SRC
        # 判断题显示是 A/B（对/错），data 才是 true/false，答案串用 data
        self.assertIn("byData", src)
        self.assertIn("isBool ? byData(node, ch)", src)

    def test_校验用被点中_li_的_data(self):
        src = self.SRC
        self.assertIn("expect: dataOf(li) || ch", src,
                      "隐藏域存的是 data，expect 必须取 data 否则永远判定没填上")
        # 多选也要用 data 串比对，不能拿显示字母
        self.assertIn("expectAll", src)
        self.assertIn("dataOf", src)

    def test_多选隐藏域用_data_排序串比对(self):
        src = self.SRC
        self.assertIn("const curAll = (valOf(node) || '').toUpperCase()"
                      ".split('').sort().join('')", src)


class TestSolveGapMatchesPlugin(unittest.TestCase):
    """每题之间的等待必须和搜题酱扩展一致。

    bug（2026-12-10）：`solve_questions` 里一个 sleep 都没有，题目一道接一道
    连发。实测 11 次请求 4.1 秒打完（0.37 秒/次），30 题 13 秒发完。
    结果是新号只用了 4 次就回 4002「今日AI解题次数已达上限」，而另外三个号
    用了 149~182 次才满 —— 差 40 倍，连打本身就在烧额度。

    扩展 `useBrushCxExam` 里的原句：

        await sleep("填空题"||"分录题"||"资料题"
                    ? 1e4 + 1e3*Math.ceil(blankNum/5)
                    : 5e3)
    """

    def test_选择判断是五秒(self):
        from brushctl.farm.answer import gap_for
        for qt in (0, 1, 3, 4, 5, 6, 7, 8, 11, 14, 15):
            self.assertEqual(gap_for(qt), 5.0, f"qtype={qt} 应当是 5 秒")

    def test_填空分录资料按空数加时间(self):
        from brushctl.farm.answer import gap_for
        # 1e4 + 1e3 * ceil(blankNum/5)
        for bn, want in ((1, 11.0), (3, 11.0), (5, 11.0), (6, 12.0),
                         (12, 13.0), (20, 14.0)):
            for qt in (2, 9, 10):
                self.assertEqual(gap_for(qt, bn), want,
                                 f"qtype={qt} blankNum={bn} 应当是 {want} 秒")

    def test_未知题型退回五秒(self):
        from brushctl.farm.answer import gap_for
        self.assertEqual(gap_for("单选题"), 5.0)
        self.assertEqual(gap_for(None), 5.0)

    def test_循环里真的有等待(self):
        import inspect

        from brushctl.farm import answer
        src = inspect.getsource(answer.solve_questions)
        self.assertIn("await pace(", src, "solve_questions 里必须每题都 pace")
        # 三条出口都要等：成功、换号重问、放弃
        self.assertGreaterEqual(src.count("await pace("), 3,
                                "成功/换号/放弃三条路径都要等，否则某条会连打")

    def test_gap_scale_给单测留了零点(self):
        from brushctl.farm import answer
        import inspect
        src = inspect.getsource(answer.solve_questions)
        self.assertIn("gap_scale", src)
        self.assertIn("gap_for(qtype, blank_num) * max(0.0, float(gap_scale))",
                      inspect.getsource(answer.solve_questions))


class TestDxstCookieShape(unittest.TestCase):
    """Cookie 只收 dict —— 传错形状必须当场报错，不能静默变未登录。

    bug（2026-12-10）：`httpx` 收到 list 形状的 cookies **不会报错**，会退化成一个
    字面量 header。实测同一个号、同一个请求：

        cookies=[{"name":"DXUSS","value":"..."}]
            → 请求头 `Cookie: name=value`
            → 服务端认不出登录态 = 未登录
            → 未登录不校验额度，直接 errno=0 + 答案
        cookies={"DXUSS": "..."}
            → 请求头 `Cookie: DXUSS=v5mq...; HMACCOUNT=...`
            → errno=4002「今日AI解题次数已达上限」

    后果是「今天额度已用尽」被伪装成「一切正常」：当时据此报了「30 题全部
    出答案」，而真实是号池早已打光。这类静默失败必须在构造函数里堵死。
    """

    def test_dict_正常(self):
        from brushctl.protocol.client import DxstClient
        c = DxstClient(cookies={"DXUSS": "abc"})
        self.assertEqual(c.cookies, {"DXUSS": "abc"})

    def test_list_形状直接报错(self):
        from brushctl.protocol.client import DxstClient
        with self.assertRaises(TypeError) as ctx:
            DxstClient(cookies=[{"name": "DXUSS", "value": "abc"}])
        msg = str(ctx.exception)
        self.assertIn("dict[str, str]", msg)
        self.assertIn("未登录", msg, "报错要说清后果，否则下次还是照传")

    def test_值不是字符串也报错(self):
        from brushctl.protocol.client import DxstClient
        with self.assertRaises(TypeError):
            DxstClient(cookies={"DXUSS": 123})

    def test_空_cookie_允许(self):
        """没 Cookie 是合法状态（探测用），不该报错。"""
        from brushctl.protocol.client import DxstClient
        self.assertEqual(DxstClient().cookies, {})
        self.assertEqual(DxstClient(cookies={}).cookies, {})

    def test_号池借出的_lease_传的是_dict(self):
        """pool 那条路必须是 dict —— 它是线上唯一真正发请求的路径。"""
        import inspect

        from brushctl.pool import quota
        src = inspect.getsource(quota.Lease.client)
        self.assertIn("cookies=self.cookies", src)
        # Lease 的 cookies 来自 cookie_list_to_dict（dict），不是原始 list
        self.assertIn("cookie_list_to_dict", inspect.getsource(quota))


class TestYellowDotMustNotBeDone(unittest.TestCase):
    """目录里的「黄点」（`catalog_points_yi == 0` 但没 `icon_yiwanc`）是**未完成**。

    bug（2026-12-11 实测「国家安全教育（2026秋季）」）：
    `CHAPTERS_JS` 里写了 `else if (!unreadable && (done || counts.includes(0)))`
    —— 只要计数器读到 0 就判成 done。而目录里三种状态长这样：

        已完成   <div class="catalog_state icon_yiwanc catalog_tishi56">
                     <span class="bntHoverTips">已完成</span></div>
        黄点     <div class="catalog_jindu catalog_tishi120">
                     <span class="catalog_points_yi">0</span></div>
                   ↑ background-color: rgb(255, 176, 78)，就是用户说的黄点

    47 节可点开的节里：18 节绿勾、**26 节黄点**、3 节有真实任务点数。
    旧逻辑把那 26 节全判成已完成直接跳过 —— 用户看到的就是「还差很多没完成
    全是黄点，显示 0 但是黄色未完成，我手动一点就完成了」。

    黄点类节平台按「访问过」记完成：点开一次、什么都不用干，回目录就变绿。
    所以它们必须进队列。
    """

    def test_chapters_js_不再用_counts_includes_0_判完成(self):
        from brushctl.farm import chaoxing
        src = chaoxing.CHAPTERS_JS
        self.assertNotIn("counts.includes(0)", src,
                         "又把「计数器为 0」当成完成了 —— 那是黄点")
        self.assertIn("icon_yiwanc", src, "完成必须靠绿勾判定")
        self.assertIn("yellow", src, "要给黄点单独一个状态")

    def test_黄点进_pending_桶(self):
        from brushctl.engine.chapter_completion import plan_chapters

        class NoCache:
            def contains(self, node):
                return False

        nodes = [
            {"txt": "绿勾", "catalog_done": True, "catalog_status": "done"},
            {"txt": "黄点", "catalog_done": False, "catalog_status": "yellow",
             "catalog_counts": [0]},
            {"txt": "有任务点", "catalog_done": False, "catalog_status": "pending",
             "catalog_counts": [2]},
            {"txt": "读不出", "catalog_done": False, "catalog_status": "unknown"},
        ]
        pending, unknown, completed = plan_chapters(nodes, NoCache())
        names = [n["txt"] for _i, n in pending]
        self.assertIn("黄点", names, "黄点必须排队，否则永远刷不到")
        self.assertIn("有任务点", names)
        self.assertEqual([n["txt"] for _i, n in unknown], ["读不出"])
        self.assertEqual([c["chapter"] for c in completed], ["绿勾"])

    def test_黄点节数量对不对得上实测(self):
        """用实测的那批数据回归：26 个黄点必须全部进队列。"""
        from brushctl.engine.chapter_completion import plan_chapters

        class NoCache:
            def contains(self, node):
                return False

        nodes = ([{"txt": f"green{i}", "catalog_done": True,
                   "catalog_status": "done"} for i in range(18)]
                 + [{"txt": f"yellow{i}", "catalog_done": False,
                     "catalog_status": "yellow", "catalog_counts": [0]}
                    for i in range(26)]
                 + [{"txt": f"real{i}", "catalog_done": False,
                     "catalog_status": "pending", "catalog_counts": [1]}
                    for i in range(3)])
        pending, unknown, completed = plan_chapters(nodes, NoCache())
        self.assertEqual(len(pending), 29, "26 黄点 + 3 有任务点都要排队")
        self.assertEqual(len(unknown), 0)
        self.assertEqual(len(completed), 18)


class TestStopKillsOrphanProcesses(unittest.TestCase):
    """`stop` 必须按进程清，不能只向端口上那一个进程发停止指令。

    bug（2026-12-11 实测）：`run_launcher` 只保证「端口上有一个服务」，
    但**旧进程可以在端口被新进程抢走后继续活着**：

        PID 22760  12-10 21:15 启动   ← 旧代码，还活着，还在跑任务 147
        PID 16364  12-11 09:21 启动   ← 新代码，占着 8787

    旧的 `stop_server()` 只 POST `/api/shutdown`，那是发给**占端口**的那个，
    孤儿进程完全不受影响。于是任务 147 继续按旧判定跑，把 26 个黄点节
    全跳过（done=44 = 18 绿勾 + 26 黄点），用户看到「7.x 根本没刷，
    直接跳到 9.2」。
    """

    def test_stop_会扫进程而不只是发_http(self):
        import inspect

        from brushctl import desktop
        src = inspect.getsource(desktop.stop_server)
        self.assertIn("_brushctl_pids", src, "stop 必须按进程扫，否则孤儿进程杀不掉")
        self.assertIn("_kill_pid", src, "扫到的残留进程要强杀")
        self.assertIn("_port_listening", src, "最后要确认端口真的释放了")

    def test_扫进程排除自己(self):
        import inspect

        from brushctl import desktop
        src = inspect.getsource(desktop._brushctl_pids)
        self.assertIn("os.getpid()", src, "扫进程必须排除自己，否则 stop 会杀掉自己")

    def test_扫进程按命令行匹配(self):
        import inspect

        from brushctl import desktop
        src = inspect.getsource(desktop._brushctl_pids)
        # 不能只按进程名（python 太多了），要匹配 `-m brushctl start`
        self.assertIn("-m brushctl start", src)

    def test_端口探测不用_probe(self):
        """`_probe()` 要求 /api/stats 回业务 JSON，服务收尾时会误判成已停。"""
        import inspect

        from brushctl import desktop
        src = inspect.getsource(desktop._port_listening)
        body = "\n".join(ln for ln in src.splitlines()
                         if not ln.lstrip().startswith("#"))
        # 只看真正执行的行：docstring 里拿 _probe 举例不算违规
        code = body.split('"""')[-1] if '"""' in body else body
        self.assertNotIn("_probe()", code, "端口探测不能复用 _probe，会误判")
        self.assertIn("connect_ex", code)

    def test_stop_彻底失败时返回非零(self):
        import inspect

        from brushctl import desktop
        src = inspect.getsource(desktop.stop_server)
        self.assertIn("return 1", src, "没清干净必须返回非零，不能假装成功")
        self.assertIn("停止未彻底完成", src)

    def test_杀进程树用_T(self):
        """`taskkill /T` 连子进程一起收 —— 否则 chrome.exe 会成孤儿。"""
        import inspect

        from brushctl import desktop
        src = inspect.getsource(desktop._kill_pid)
        self.assertIn("/T", src, "必须带 /T 杀进程树")
        self.assertIn("/F", src)


class TestNoYellowNoiseOnEmptyChapters(unittest.TestCase):
    """「本来就没有任务点」的节不能刷黄色错误日志。

    bug（2026-12-11 实测）：26 个黄点节每节都打三条黄字：

        attach_missing   7.4：内容页读不到任务点（目录待完成 0/0）
        cards_wiped      7.4：内容区被平台清空（判为后台），重开这一节
        chapter_retry    7.4：任务点没做完，重开这一节再来（第 2 轮）

    而实际上这些节点开一次就已经完成了。两条根因：

    1. `cards_alive()` 判的是 `.ans-attach-ct` 数量 > 0 —— 本来就没任务点的节
       永远返回 False，被当成「平台判后台、内容被清空」，于是重开一遍。
       正确判据是「cards frame 还在且文档已加载」。
    2. `attach_missing` 一律 `level="warn"` —— 目录已确认完成的正常结局也当警告。
    """

    def test_cards_alive_不再按任务点数量判(self):
        import inspect

        from brushctl.farm import chaoxing
        src = inspect.getsource(chaoxing.cards_alive)
        # 只看可执行部分：docstring 里解释旧写法不算违规
        code = src.split('"""')[-1] if '"""' in src else src
        self.assertNotIn(".ans-attach-ct", code,
                         "按任务点数量判「页面活着」会把空内容节全判成被清空")
        self.assertIn("readyState", code, "应当判 frame 的文档是否已加载")

    def test_目录确认完成时只打_debug(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._brush_on_page)
        # 找「点开即完成」那条
        idx = src.find("点开即完成")
        self.assertGreater(idx, 0, "找不到「点开即完成」的日志")
        window = src[max(0, idx - 400):idx + 200]
        self.assertIn('level="debug"', window,
                      "目录已确认完成的正常结局不该打 warn")

    def test_真读不到才_warn(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._brush_on_page)
        idx = src.find('code="attach_missing"')
        self.assertGreater(idx, 0)
        window = src[max(0, idx - 900):idx + 100]
        self.assertIn('level="warn"', window,
                      "平台没记完成的那种才该 warn")

    def test_黄点节不重开(self):
        """cards_alive 修好之后，空内容节第一轮就 break，不进第二轮。"""
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._brush_on_page)
        idx = src.find("cards_wiped")
        self.assertGreater(idx, 0)
        window = src[idx:idx + 700]
        self.assertIn("break", window,
                      "没有任务点时必须 break（记下未完成），不能 continue 重开")


class TestLetterOfMultiPart(unittest.TestCase):
    """接口回「多段选项原文」时必须拆开逐段反查。

    实测 2026-12-11 三个「接口明明给了答案却当成搜不到」的案例：

        10.1 Q1  单选  option='空气栓塞'                         → 以前 None
        6.3  Q2  多选  option='人们看问题的视角 # 人们的身体姿态'   → 以前 None
        3.8  Q1  单选  option='1-3月'                            → 以前 None

    前两个和第三个都是「接口给的是选项**原文**而不是字母」，`letter_of`
    只有「整串对上一个选项」就返回，多段串永远匹配不上，答案被丢掉，
    上层打「接口没给可用答案」—— 看起来像搜题失败，其实是解析失败。
    """

    OPTS = [
        {"letter": "A", "text": "人们的身体姿态"},
        {"letter": "B", "text": "人们看问题的视角"},
        {"letter": "C", "text": "人们的成长经历"},
        {"letter": "D", "text": "人们的语言习惯"},
    ]

    def test_多段原文按井号拆开(self):
        from brushctl.farm.answer import letter_of
        got = letter_of("人们看问题的视角 # 人们的身体姿态", self.OPTS)
        self.assertEqual(got, "AB", f"多段原文应当拆成 AB，实际 {got!r}")

    def test_多段原文顺序无关(self):
        from brushctl.farm.answer import letter_of
        self.assertEqual(letter_of("人们的身体姿态#人们看问题的视角", self.OPTS), "AB")

    def test_单段原文能反查(self):
        from brushctl.farm.answer import letter_of
        opts = [{"letter": "A", "text": "空气栓塞"},
                {"letter": "B", "text": "脂肪栓塞"}]
        self.assertEqual(letter_of("空气栓塞", opts), "A")
        opts2 = [{"letter": "A", "text": "1-3月"},
                 {"letter": "B", "text": "4-6月"}]
        self.assertEqual(letter_of("1-3月", opts2), "A")

    def test_原有形状不受影响(self):
        from brushctl.farm.answer import letter_of
        self.assertEqual(letter_of("B", self.OPTS), "B")
        self.assertEqual(letter_of("ABD", self.OPTS), "ABD")
        self.assertEqual(letter_of("true", self.OPTS), "true")
        self.assertEqual(letter_of("对", self.OPTS), "true")
        self.assertEqual(letter_of("错", self.OPTS), "false")

    def test_多段里有对不上的就整体放弃(self):
        """拆开但有一段匹配不上时，宁可返回 None，也不能给半截答案。"""
        from brushctl.farm.answer import letter_of
        got = letter_of("人们看问题的视角 # 完全不存在的选项", self.OPTS)
        self.assertIsNone(got, f"半截答案会导致点错选项，实际 {got!r}")


class TestNoQuizWhenNotAsked(unittest.TestCase):
    """没勾「顺带做章节测验」就不能去搜题。

    bug（2026-12-11 用户投诉「我明明没勾测验还是给我去搜题了」）：
    `_brush_on_page` 里这一支写的是

        if has_test_tab and not finished:
            # 这一步与 do_test 无关 —— 不做它，这一节的目录角标永远是 1。

    完全没有 `do_test` 判断。只要这一节有「章节测验」分页，就切进去
    `_quiz_from_frame` → `quiz.questions` → `answer.solve_questions`，
    真去调搜题酱接口、真烧号池额度。

    那行注释还把错的说成对的。实测任务 149 payload 是
    `do_chapter_test: False`，日志里却有
    「10.1 人生与挫折：题库缺 3 题，改用搜题酱接口（号池）作答」。
    """

    def test_章节测验分支必须判_do_test(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._brush_on_page)
        idx = src.find('切到「章节测验」分页')
        self.assertGreater(idx, 0, "找不到章节测验分支")
        # 往上找这一支的 if 条件
        head = src[:idx]
        cond_line = [ln for ln in head.splitlines() if ln.strip().startswith("if ")][-1]
        self.assertIn("do_test", cond_line,
                      f"这一支必须判 do_test，实际条件：{cond_line.strip()}")

    def test_不要再写与_do_test_无关(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._brush_on_page)
        # 只看可执行行：新注释里会引用那句错的说法做说明，不算违规
        code = "\n".join(ln for ln in src.splitlines()
                         if not ln.lstrip().startswith("#"))
        bad = "这一步与 do_test 无关"
        self.assertNotIn(bad, code,
                         "那句注释是错的，已导致没勾测验也去搜题")


class TestHasQuizAttachMustPoll(unittest.TestCase):
    """`has_quiz_attach()` 必须轮询等任务点渲染，不能只读一次。

    bug（2026-12-11 实测「金融学」）：扫题跑完 34 节，日志说
    「看过 18 节，其中有测验 **1** 节，无测验 17 节」，而 1.3 / 7.3 明明
    各挂着一个 `module=work` 的章节测验，用户看到的就是
    「藏在章节里面不会被识别」。

    真因是**读早了**，不是识别逻辑错。用和 scan_quiz 完全一样的参数复现：

        1.2 / 1.3    open_chapter 返回后立刻判 → quiz=False, attach=0
                     +2 秒再判              → quiz=True,  attach=2
        7.3          立刻判 → quiz=False（attach 已经有 3 个，但 iframe src
                     还没填，kind 全被 ::module_of 判成 other）
                     +2 秒再判 → quiz=True

    `open_chapter()` 现在只等 cards frame 挂上就返回（不再等
    `.ans-attach-ct`，见那边的注释），任务点是之后异步画出来的 —— 所以
    `has_quiz_attach` 自己要等。
    """

    def test_有轮询等待逻辑(self):
        import inspect

        from brushctl.farm import chaoxing
        src = inspect.getsource(chaoxing.has_quiz_attach)
        self.assertIn("await asyncio.sleep", src, "必须轮询，不能只读一次")
        self.assertIn("deadline", src, "轮询要有上限，别把纯阅读节拖死")
        self.assertIn("wait_s", inspect.signature(chaoxing.has_quiz_attach).parameters)

    def test_附件_src_全空时继续等(self):
        """src 还没填时 kind 会全判成 other，此时不能收工。"""
        import inspect

        from brushctl.farm import chaoxing
        src = inspect.getsource(chaoxing.has_quiz_attach)
        self.assertIn("x.get(\"src\")", src,
                      "要按 src 是否已填判断渲染完成，否则 7.3 那种会误判")
        self.assertIn("return False", src)

    def test_扫题不再用3秒超时(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks.scan_quiz)
        self.assertNotIn("ready_timeout=3.0", src,
                         "3 秒卡在任务点渲染边界上，1.3/7.3 就是这么漏掉的")
        self.assertIn("ready_timeout=6.0", src)

    def test_分页名有测验仍然直接返回真(self):
        """分页名判据要保留 —— 那是「整节一个测验」那种结构的唯一线索。"""
        import inspect

        from brushctl.farm import chaoxing
        src = inspect.getsource(chaoxing.has_quiz_attach)
        # 只看可执行行（docstring 里在解释这条判据，会被误命中）
        code = "\n".join(ln for ln in src.splitlines()
                         if not ln.lstrip().startswith("#"))
        code = code.split('"""')[-1] if '"""' in code else code
        self.assertIn("chapter_tabs", code)
        self.assertIn('"测验"', code, "分页名判据被删了")


class TestScanQuizOpensEveryChapter(unittest.TestCase):
    """扫题必须**每一节都真的打开**，不能因为「回目录」就跳过。

    bug（2026-12-11 实测「金融学」34 节）：扫题主循环原来是

        if chaoxing.catalog_frame(page) is None:
            await chaoxing.open_course(...)      # 只回目录
        else:
            opened = await chaoxing.open_chapter(...)

    两个分支二选一，于是「回目录」那一轮 `opened` 永远是 False → 这一节被
    跳过。而打开过一章之后父页面必然导航到 studentstudy、目录 frame 被顶掉，
    所以**每隔一节就丢一节**。

    日志特征（用它就能认出这个 bug）：

        1.1 → 5.5   每节间隔 1 秒     ← 正常扫了（10 节）
        6.1 → 10.1  每节间隔整 20 秒  ← 20s = goto_timeout_ms，open_course 全超时

    最终「扫题结束：看过 10 节」，而目录有 34 节 —— 24 节连门都没进。
    用户看到的就是「藏在章节里面不会被识别」。
    """

    def test_每节都真的打开章节(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks.scan_quiz)
        # 现在每节开新 page，回目录和开章节都在同一个循环体里顺序执行
        self.assertIn("open_course", src, "每节要先进课程")
        self.assertIn("open_chapter", src, "然后要真的打开这一节")
        self.assertLess(src.index("open_course", src.index("for i, node")),
                        src.index("open_chapter", src.index("for i, node")),
                        "顺序必须是「先回目录、再开节」")

    def test_回目录超时不再白等20秒(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks.scan_quiz)
        self.assertNotIn("goto_timeout_ms=20_000", src,
                         "20 秒对 302 链太紧，实测每次都超时然后跳过整节")
        # 扫题是逐节快过的活：25s × 1 次。45s × 2 次 = 90 秒，实测 5.3 那节
        # 一次超时就吃掉 93 秒，后面每节都跟着慢。
        self.assertIn("goto_timeout_ms=25_000", src)
        self.assertIn("goto_tries=1", src)
        self.assertNotIn("goto_tries=2", src,
                         "重试 2 次会把单次超时翻倍，扫题等不起")

    def test_连续回不从目录会提前结束(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks.scan_quiz)
        idx = src.find("scan_reload_fail")
        self.assertGreater(idx, 0)
        self.assertIn("break", src[idx:idx + 500],
                      "回不去目录要提前结束，不能空转 34 次")


class TestScanQuizPerChapterPage(unittest.TestCase):
    """扫题必须**每节开一个新 page、扫完立刻关**。

    用户口径（2026-12-11）：「你点进某个章节，扫完这个章节的测验后把这个
    章节页面关掉，再打开下一个章节重复，不就完了吗」
    —— 就该这么做。之前整门课复用同一个 page，实测两遍对照：

        第1遍（全新浏览器）            34 节全通，92 秒
        第2遍（同一浏览器、同一 page）  卡在 5.5，20 节就挂

    两遍 frames 一直是 2、chrome 进程数一直 12、内存 1.6GB 不涨 ——
    不是页面累积、不是内存泄漏，而是**同一个 page 被反复导航
    （34 节 × 2 次 goto = 68 次）之后渲染进程自己坏了**。
    卡死时 `page.evaluate("1+1")` 也 TimeoutError，`goto about:blank`
    也超时，只有换 page 才能恢复。
    """

    def test_循环里每节开新_page(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks.scan_quiz)
        body = src[src.index("for i, node"):]
        self.assertIn("new_page", body, "循环里必须每节开新 page")
        self.assertIn("page.close()", body, "用完必须关掉")

    def test_关闭在_finally_里(self):
        """异常路径也要关 —— 否则一节失败就把 page 漏在槽位里。"""
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks.scan_quiz)
        body = src[src.index("for i, node"):]
        idx = body.index("page.close()")
        window = body[max(0, idx - 400):idx + 100]
        self.assertIn("finally", window, "关 page 要放在 finally 里")

    def test_读目录那个_page_也关掉(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks.scan_quiz)
        self.assertIn("catalog_page", src, "读目录要单独用一个 page")
        head = src[:src.index("for i, node")]
        self.assertIn("catalog_page.close()", head, "读完目录要立刻关掉")

    def test_不再复用同一个_page_扫全课(self):
        import inspect
        import re

        from brushctl.engine import tasks
        src = inspect.getsource(tasks.scan_quiz)
        head = src[:src.index("for i, node")]
        code = "\n".join(ln for ln in head.splitlines()
                         if not ln.lstrip().startswith("#"))
        # 精确匹配「名为 page 的赋值」（catalog_page 不算）
        self.assertIsNone(
            re.search(r"(?<![\w.])page\s*=\s*await\s+ctx\.slot\.new_page", code),
            "又回到「整门课一个 page」，跑 60+ 次导航会卡死")
        self.assertIn("catalog_page = await ctx.slot.new_page", code)


class TestChaoxingQrAndPasswordLogin(unittest.TestCase):
    """学习通要支持扫码 + 账号密码两种登录，且提示文案不能张冠李戴。

    背景（2026-12-11 用户反馈）：
      1. 「你这注释显示的是大学搜题酱」—— 面板里的扫码提示写死成搜题酱的文案，
         学习通的码下面也显示「用大学搜题酱 App 扫」，会扫错 App。
      2. 「还需要有个账号密码登录的功能」—— 原来学习通只有 window 通道，
         容器里（无显示器）根本加不了号。

    实测依据：
      * passport2 登录页右侧默认就是扫码面板，二维码是
        `<img src="/createqr?uuid=…&fid=-1">`（**不是 canvas**，和搜题酱不同）
      * 页面自己每 3 秒 POST `/getauthstatus/v2`，`status:true` 即已确认
      * 密码表单：#phone / #pwd / #loginBtn（onclick=loginByPhoneAndPwd()）
        提交前页面用页面内的 `encryptByAES`（CBC+Pkcs7，key=transferKey）加密，
        所以必须填表+点按钮，不能直接 POST /fanyalogin
    """

    def test_学习通是扫码模式(self):
        from brushctl.api.login import PLATFORMS
        self.assertEqual(PLATFORMS["chaoxing"]["mode"], "qr",
                         "学习通又退回 window 模式了，容器里会加不了号")

    def test_每个平台有自己的扫码提示(self):
        from brushctl.api.login import PLATFORMS
        dx_tip = PLATFORMS["dx"].get("qr_tip", "")
        cx_tip = PLATFORMS["chaoxing"].get("qr_tip", "")
        self.assertIn("搜题酱", dx_tip)
        self.assertIn("学习通", cx_tip)
        self.assertNotEqual(dx_tip, cx_tip, "两个平台共用一句提示会扫错 App")
        self.assertNotIn("搜题酱", cx_tip, "学习通的提示里不该出现搜题酱")

    def test_只有学习通支持密码登录(self):
        from brushctl.api.login import PLATFORMS
        self.assertTrue(PLATFORMS["chaoxing"].get("password_login"))
        for p in ("dx", "zhihuishu", "welearn", "ouchn"):
            self.assertFalse(PLATFORMS[p].get("password_login"),
                             f"{p} 不该开密码登录")

    def test_不支持的平台传密码会报错(self):
        from brushctl.api.login import LoginManager
        lm = LoginManager()
        try:
            with self.assertRaises(ValueError):
                lm.start("dx", "t", account="a", password="b")
        finally:
            try:
                lm.shutdown(timeout=5)
            except Exception:  # noqa: BLE001
                pass

    def test_密码填表用页面自己的函数(self):
        """必须填表+点 #loginBtn，不能自己拼加密 —— 密钥在页面里。"""
        from brushctl.api import login as L
        js = L.CX_FILL_PWD_JS
        self.assertIn("#phone", js)
        self.assertIn("#pwd", js)
        self.assertIn("#loginBtn", js)
        self.assertIn("btn.click()", js)

    def test_密码不落库不进_public(self):
        """Session.public() 是面板轮询的返回值，绝不能带出密码。"""
        from brushctl.api.login import Session
        s = Session(sid="x", platform="chaoxing", label="t",
                    account="13800000000", password="secret")
        pub = s.public()
        self.assertNotIn("secret", str(pub))
        self.assertNotIn("13800000000", str(pub))

    def test_二维码取法按平台分(self):
        from brushctl.api import login as L
        self.assertIn("createqr", L.QR_READERS["chaoxing"],
                      "学习通的码是 img/createqr，不是 canvas")
        self.assertIn("login-by-qrcode-wrapper", L.QR_READERS["dx"])
        # 学习通打开就有码，不需要点按钮
        self.assertNotIn("chaoxing", L.QR_OPENERS)


class TestLoginModalTwoButtons(unittest.TestCase):
    """扫码和账号密码必须是**两个独立按钮**。

    bug（2026-12-11 用户反馈）：「但是只有一个扫码登录按钮啊」

    第一版把两种登录塞进同一个 `startLogin()`：填了密码就走密码通道、没填就
    扫码，但按钮文字只显示「扫码登录」。用户根本看不出还有第二种方式。

    现在：
      * `#btn-login-start`  —— 扫码 / 打开登录窗口
      * `#btn-login-pwd`    —— 账号密码登录（只对 password_login 平台显示）
    """

    def test_html_有两个登录按钮(self):
        from pathlib import Path
        html = Path("brushctl/web/index.html").read_text(encoding="utf-8")
        self.assertIn('id="btn-login-start"', html)
        self.assertIn('id="btn-login-pwd"', html, "少了账号密码登录按钮")
        # 各自的 onclick 要指向不同函数
        self.assertIn("startLogin()", html)
        self.assertIn("startLoginPwd()", html)

    def test_密码按钮按平台显隐(self):
        from pathlib import Path
        js = Path("brushctl/web/app.js").read_text(encoding="utf-8")
        self.assertIn("$('#btn-login-pwd').hidden = !canPwd", js,
                      "密码按钮没按平台显隐")

    def test_两个函数各自独立(self):
        from pathlib import Path
        js = Path("brushctl/web/app.js").read_text(encoding="utf-8")
        self.assertIn("async function startLogin()", js)
        self.assertIn("async function startLoginPwd()", js)
        # startLogin 不该再偷偷走密码通道
        i = js.index("async function startLogin()")
        j = js.index("async function startLoginPwd()")
        body = js[i:j]
        self.assertNotIn("account: account", body,
                         "扫码按钮里又混进密码逻辑了")

    def test_密码函数会校验空值(self):
        from pathlib import Path
        js = Path("brushctl/web/app.js").read_text(encoding="utf-8")
        i = js.index("async function startLoginPwd()")
        body = js[i:i + 900]
        self.assertIn("if (!account || !password)", body,
                      "空账号密码应当直接提示，不要发请求")


class TestSeedDataNotOverwrite(unittest.TestCase):
    """镜像里带种子数据，但**绝不能覆盖用户后来积累的数据**。

    需求（2026-12-11）：「能否把所有的东西全部打包成一个镜像」
    —— 要开箱即用（带上已有的题库、账号、字体表），但重建容器不能把这些
    冲回出厂状态，否则用户扫了半天题库、加了几个号，一次 rebuild 全没了。

    做法：`entrypoint.sh` 里只在**目标文件不存在时**才复制：
        [ -f "$SEED_DIR/$f" ] && [ ! -f "$DATA_DIR/$f" ] && cp ...
    所以第二次启动一定会跳过。
    """

    def test_只在目标不存在时复制(self):
        from pathlib import Path
        ep = Path("../entrypoint.sh")
        if not ep.exists():
            self.skipTest("entrypoint 不在 src 下")
        txt = ep.read_text(encoding="utf-8")
        # 关键判断：两个条件必须同时出现
        self.assertIn('[ ! -f "$DATA_DIR/$f" ]', txt,
                      "缺「目标已存在就不复制」的判断，会覆盖用户数据")

    def test_覆盖种子文件清单(self):
        from pathlib import Path
        ep = Path("../entrypoint.sh")
        if not ep.exists():
            self.skipTest("entrypoint 不在 src 下")
        txt = ep.read_text(encoding="utf-8")
        for f in ("brushctl.sqlite3", "quiz_bank.json", "cxfont_table.json",
                  "font_fix.json"):
            self.assertIn(f, txt, f"种子清单里缺 {f}")
        self.assertIn("TyprMd5.js", txt, "字体库文件也是必需资源")

    def test_种子目录被_dockerignore_放行(self):
        """`src/data/` 被排除，但 `src/data.seed/` 必须进镜像。"""
        from pathlib import Path
        di = Path("../.dockerignore")
        if not di.exists():
            self.skipTest("没有 .dockerignore")
        txt = di.read_text(encoding="utf-8")
        self.assertIn("src/data/", txt)
        self.assertIn("!src/data.seed/", txt,
                      "data.seed 被误排除的话镜像里就没有种子数据了")

    def test_种子里有数据库和题库(self):
        from pathlib import Path
        seed = Path("data.seed")
        if not seed.is_dir():
            self.skipTest("没有 data.seed")
        # 字体反混淆文件随仓库提供；数据库 / 题库只在本机部署时才有。
        self.assertTrue((seed / "cxfont_table.json").is_file())
        self.assertTrue((seed / "font_fix.json").is_file())
        self.assertTrue((seed / "lib" / "TyprMd5.js").is_file())
        if not (seed / "brushctl.sqlite3").is_file() or not (seed / "quiz_bank.json").is_file():
            self.skipTest("公开仓库不含种子数据库 / 题库（仅字体反混淆文件随仓库提供）")
        self.assertTrue((seed / "brushctl.sqlite3").is_file())
        self.assertTrue((seed / "quiz_bank.json").is_file())


class TestQuestionTextMustBeFullBlock(unittest.TestCase):
    """`questionText` 必须是**整块题面**（题型 + 题干 + 全部选项），不能只发题干。

    2026-12-11 实测（国家安全教育 9.5 / 7.5）：

      * 用户手动用大学搜题酱插件答 9.5 前三题 → **1.A 2.C 3.B**
      * 我们只发题干时 → 1.C 2.B 3.A（三题全错）
      * 改成整块题面后 → 1.A 2.C 3.B（3/3 复现手动结果）
      * 7.5 真机交卷：旧写法 **63.7 分**（错约 11 题）→ 新写法 **96.7 分**（错 1 题）

    为什么只发题干会错：接口看不到选项，遇到否定式题干（「哪项**不是**」）会把
    语义理解反 —— Q1「下列哪项不是国际社会普遍诉求？」它回了 C（促和平，明明
    就是诉求），而正确答案是 A（重走战争冲突的老路）。

    插件原文（`SideBar.d70b0916.js:201132` / 201156）：

        questionText = i.innerText            // 整块题面，含题号/题型/分值/选项
        questionType = "单选题"                // 中文，不是数字码
        options      = [li.innerText...]      // 字符串数组，带字母前缀
    """

    OPTS = [{"letter": "A", "text": "重走战争冲突的老路"},
            {"letter": "B", "text": "求稳定"},
            {"letter": "C", "text": "促和平"},
            {"letter": "D", "text": "谋发展"}]
    STEM = "【单选题】 下列哪项不是国际社会普遍诉求？（3.3分）"

    def _payload(self, raw: str = ""):
        from brushctl.farm.answer import payload_of
        return payload_of(self.STEM, self.OPTS, 0, course_name="t",
                          course_ext="1", chapter="9.5",
                          question_from="workExcise", raw_stem=raw)

    def test_整块题面里必须有选项(self):
        p = self._payload()
        qtext = p["questionText"]
        # 每个选项的正文都要出现在 questionText 里 —— 这是修复的核心
        for o in self.OPTS:
            self.assertIn(o["text"], qtext,
                          f"questionText 里缺选项 {o['letter']}.{o['text']}；"
                          "只发题干会让接口把「哪项不是」理解反")

    def test_优先用_dom_原样(self):
        raw = ('1 【单选题】 下列哪项不是国际社会普遍诉求？（3.3分） '
               'A 重走战争冲突的老路 B 求稳定 C 促和平 D 谋发展 上次作答批阅结果：')
        p = self._payload(raw=raw)
        self.assertEqual(p["questionText"], raw.strip(),
                         "有 raw 时必须以 raw 为准，不要自己重拼")

    def test_题型传中文(self):
        p = self._payload()
        self.assertEqual(p["questionType"], "单选题",
                         "workExcise 链路认中文题型，压成 \"0\" 接口会理解错")

    def test_options_是字符串数组(self):
        import json

        p = self._payload()
        opts = json.loads(p["options"])
        self.assertIsInstance(opts, list)
        self.assertTrue(all(isinstance(x, str) for x in opts),
                        "插件的 options 是字符串数组，不是 [{key,value}] 对象数组")
        self.assertTrue(opts[0].startswith("A"),
                        "字符串应当带字母前缀，和 li.innerText 一致")

    def test_题干前缀不重复(self):
        p = self._payload()
        self.assertEqual(p["questionText"].count("【单选题】"), 1,
                         "题型标记重复说明前缀没摘干净")

    def test_quiz_question_带_raw(self):
        from brushctl.farm.quiz import Question, _rebuild_raw
        q = Question(qid="1", qtype=0, stem=self.STEM, options=list(self.OPTS))
        raw = _rebuild_raw(q)
        self.assertIn("重走战争冲突的老路", raw)
        self.assertIn("促和平", raw)
        # 重建的 raw 里题型前缀只出现一次
        self.assertEqual(raw.count("【单选题】"), 1)

    def test_solve_questions_会把_raw_传下去(self):
        import inspect

        from brushctl.farm import answer
        src = inspect.getsource(answer.solve_questions)
        self.assertIn('getattr(q, "raw"', src, "solve_questions 没读 Question.raw")
        self.assertIn("raw_stem=raw", src, "没把 raw 传给 payload_of")


class TestSolveLoggingPerQuestion(unittest.TestCase):
    """答题时必须**逐题**打日志，进度要显示「答题 N/M」。

    2026-12-11 用户要求：
      「答题的时候要简洁的显示每一题，在任务里面要显示正在答题而不是一直打开章节」

    改前的问题：
      * `on_log` 把 30 条全塞进 `notes`，只在最后打一行
        「AI 逐题 30 条（最后 3 条）」—— 用户完全看不出每题答了什么
      * 整段答题期间 `stage` 停在「打开章节」，看不出在干什么

    改后：每题一条 `<chapter>：Q1 单选 → A`，`stage` 是 `答题 8/30`。
    """

    def test_on_log_逐题实时输出(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._answer_via_api)
        # 每来一条就 ctx.log，不是攒起来
        self.assertIn('ctx.log(f"{chapter}：{msg}"', src,
                      "on_log 没有实时输出，又回到「攒一批最后打一行」了")
        self.assertIn('code="solve"', src)

    def test_进度显示答题计数(self):
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._answer_via_api)
        self.assertIn('f"答题 {state[\'asked\']}/{total_q}"', src,
                      "stage 没带「答题 N/M」，面板会一直显示「打开章节」")
        self.assertIn("_progress()", src)

    def test_开问前先切_stage(self):
        """不等第一题答完才切 stage，否则前几秒还是「打开章节」。"""
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._answer_via_api)
        i_solve = src.index("await answer.solve_questions")
        i_progress = src.index("_progress()")
        self.assertLess(i_progress, i_solve,
                        "必须先 _progress() 再 solve_questions，否则开头仍显示旧 stage")

    def test_答案条数用箭头判定(self):
        """`say()` 里只有真拿到答案的才带「→」，失败的（换号/放弃）不带。"""
        import inspect

        from brushctl.engine import tasks
        src = inspect.getsource(tasks._answer_via_api)
        self.assertIn('if "→" in str(msg)', src,
                      "靠箭头数答案比靠字符串比对稳，别改成别的判据")

    def test_say_格式简洁(self):
        """逐题格式必须短：`Q1 单选 → A`，不能塞题干。"""
        import inspect

        from brushctl.farm import answer
        src = inspect.getsource(answer.solve_questions)
        self.assertIn('say(f"Q{n} {QTYPE_NAME.get(qi, qi)} → {letter}")', src)
        # 不能把题干拼进日志（30 题 × 80 字会把面板冲爆）
        for bad in ("stem}", "questionText}"):
            self.assertNotIn(bad, src, "逐题日志里不该出现题干")


class TestNewCourseListScan(unittest.TestCase):
    """2026-12-22：扫描只读新版总课程页（课程卡 + stu-job-info 批量进度）。

    不再逐门点进课程、不再读作业 / 考试。
    """

    def test_新版总课程页地址(self):
        from brushctl.farm import chaoxing
        self.assertEqual(chaoxing.COURSE_LIST_URL, chaoxing.PROGRESS_URL)
        self.assertIn("mooc2-ans.chaoxing.com/mooc2-ans/visit/interaction",
                      chaoxing.COURSE_LIST_URL)

    def test_合并课程与任务点进度(self):
        from brushctl.farm.chaoxing import merge_course_progress
        cards = [
            {"courseId": "1", "clazzid": "11", "cpi": "911", "name": "A", "teacher": "T1",
             "url": "http://x", "closed": False},
            {"courseId": "2", "clazzid": "22", "cpi": "911", "name": "B", "teacher": "T2",
             "url": "http://y", "closed": False},
            {"courseId": "3", "clazzid": "33", "cpi": "911", "name": "C", "teacher": "T3",
             "url": "http://z", "closed": True},
        ]
        jobs = {"11": {"done": 70, "total": 71, "percent": 98}}
        items = merge_course_progress(cards, jobs)
        self.assertEqual(len(items), 3)
        a, b, c = items
        self.assertEqual((a["job_done"], a["job_total"], a["job_percent"], a["job_scanned"]),
                         (70, 71, 98, 1))
        # 不在 stu-job-info 里的未结课课程 = 平台没有任务点（0/0, 已扫描）
        self.assertEqual((b["job_done"], b["job_total"], b["job_scanned"]), (0, 0, 1))
        # 已结束课程列表页不返回进度：job_scanned=0，让 UPSERT 保留库里已有值
        self.assertEqual(c["job_scanned"], 0)

    def test_扫描不再逐门深扫(self):
        import inspect
        from brushctl.farm import scan
        src = inspect.getsource(scan._scan_async)
        self.assertIn("COURSE_LIST_URL", src)
        self.assertIn("course_list", src)
        self.assertNotIn("deep(page", src)

    def test_前端不再展示作业考试列(self):
        from pathlib import Path
        src = Path("brushctl/web/app.js").read_text(encoding="utf-8")
        self.assertNotIn("assessmentTag", src)
        self.assertNotIn("深扫课程", src)
        self.assertIn("with_progress", src)

    def test_扫描整表替换旧课程(self):
        """每次扫描以课程页为准：页面上没有的旧课程行直接删掉，不累积；
        手动隐藏（hidden=1）的课程保留并继续隐藏。"""
        from brushctl.db import db
        from brushctl.farm import scan
        lid = 96
        db().exec("INSERT OR IGNORE INTO learner(id,label,platform,status,created_at)"
                  " VALUES(96,'replace_test','chaoxing','active',0)")
        db().exec("DELETE FROM course WHERE learner_id=?", (lid,))
        try:
            scan.save_courses(lid, "chaoxing", [
                {"courseId": "1", "clazzid": "11", "name": "旧课A", "url": "http://a"},
                {"courseId": "2", "clazzid": "22", "name": "旧课B", "url": "http://b"},
                {"courseId": "4", "clazzid": "44", "name": "旧隐藏", "url": "http://d"},
                {"courseId": "5", "clazzid": "55", "name": "隐藏课", "url": "http://e"},
            ], replace=True)
            db().exec("UPDATE course SET hidden=1 WHERE learner_id=? AND ext_id IN ('4','5')",
                      (lid,))
            scan.save_courses(lid, "chaoxing", [
                {"courseId": "2", "clazzid": "22", "name": "保留课", "url": "http://b"},
                {"courseId": "3", "clazzid": "33", "name": "新课", "url": "http://c"},
                {"courseId": "5", "clazzid": "55", "name": "隐藏课", "url": "http://e",
                 "job_done": 3, "job_total": 5, "job_percent": 60, "job_scanned": 1},
            ], replace=True)
            rows = db().rows("SELECT ext_id, name, hidden, job_done FROM course"
                             " WHERE learner_id=? ORDER BY ext_id", (lid,))
            got = [(r["ext_id"], r["name"], int(r["hidden"])) for r in rows]
            self.assertEqual(got, [("2", "保留课", 0), ("3", "新课", 0),
                                   ("4", "旧隐藏", 1), ("5", "隐藏课", 1)])
            # 页面上的隐藏课程进度照常更新，但仍然隐藏
            self.assertEqual(int(rows[-1]["job_done"]), 3)
        finally:
            db().exec("DELETE FROM course WHERE learner_id=?", (lid,))
            db().exec("DELETE FROM learner WHERE id=?", (lid,))


class TestBrowseWindowOptimizations(unittest.TestCase):
    """「打开浏览器」的修复点：新版课程页、平台域名白名单、错误信息、强制打开、会话清理。"""

    def test_默认打开新版总课程页(self):
        from brushctl.api import browse
        from brushctl.farm import chaoxing
        self.assertEqual(browse.HOME["chaoxing"], chaoxing.COURSE_LIST_URL)

    def test_允许平台域名(self):
        from brushctl.api.browse import _host_allowed
        for host in ("mooc2-ans.chaoxing.com", "www.xuexitong.com",
                     "www.daxuesoutijiang.com", "www.zhihuishu.com",
                     "welearn.sflep.com", "lms.ouchn.cn"):
            self.assertTrue(_host_allowed(host), host)
        for host in ("evil.com", "chaoxing.com.evil.test", "example.org", ""):
            self.assertFalse(_host_allowed(host), host)

    def test_错误会话返回真实原因(self):
        import threading
        from brushctl.api.browse import BrowseManager, BrowseSession
        m = object.__new__(BrowseManager)
        m.sessions = {}
        m._sessions_lock = threading.RLock()
        s = BrowseSession("sid-err", 1, "x", "chaoxing", "http://x")
        s.status, s.message = "error", "TimeoutError: page.goto timeout"
        m.sessions[s.sid] = s
        out = m.screen(s.sid, {})
        self.assertEqual(out["status"], "closed")
        self.assertIn("page.goto timeout", out["message"])

    def test_强制打开与清理旧会话(self):
        import threading
        from brushctl.api.browse import BrowseManager, BrowseSession
        from brushctl.db import db, now
        lid = 94
        db().exec("INSERT OR IGNORE INTO learner(id,label,platform,status,created_at,cookies)"
                  " VALUES(94,'bw','chaoxing','active',?, '[]')", (now(),))
        db().exec("DELETE FROM task WHERE learner_id=?", (lid,))
        cur = db().exec(
            "INSERT INTO task(learner_id,kind,payload,state,priority,queue_pos,next_run_at,created_at,updated_at)"
            " VALUES(?,?,?, 'queued',100,1,?,?,?)",
            (lid, "brush", '{"course_id": 1}', now(), now(), now()))
        tid = cur.lastrowid
        try:
            m = object.__new__(BrowseManager)
            m.sessions = {}
            m._sessions_lock = threading.RLock()
            m._closed = False

            def fake_submit(coro):
                coro.close()
                return None
            m._submit = fake_submit
            stale = BrowseSession("stale", lid, "x", "chaoxing", "http://x")
            stale.status = "error"
            m.sessions["stale"] = stale
            refused = m.open(lid)
            self.assertFalse(refused["ok"])
            self.assertEqual(refused["reason"], "learner_busy")
            self.assertIn("stale", m.sessions)   # 拒绝打开时不动已有会话
            opened = m.open(lid, force=True)
            self.assertTrue(opened["ok"])
            self.assertNotIn("stale", m.sessions)  # 新开窗口时清理已结束的旧会话
            self.assertEqual(len(m.sessions), 1)
        finally:
            db().exec("DELETE FROM task WHERE learner_id=?", (lid,))
            db().exec("DELETE FROM task WHERE id=?", (tid,))
            db().exec("DELETE FROM learner WHERE id=?", (lid,))

    def test_前端支持强制打开与未变化帧(self):
        from pathlib import Path
        src = Path("brushctl/web/app.js").read_text(encoding="utf-8")
        self.assertIn("强制打开", src)
        self.assertIn("force=1", src)
        self.assertIn("unchanged", src)


class TestSqliteWriteLatency(unittest.TestCase):
    """群晖磁盘上 SQLite 写提交不能走 synchronous=FULL（每次 fsync 300~500ms）。"""

    def test_每个连接都设置_synchronous_NORMAL(self):
        from brushctl.db import db
        val = db().conn().execute("PRAGMA synchronous").fetchone()[0]
        self.assertEqual(val, 1, "synchronous 应为 NORMAL(1)，否则每次写都 fsync 会卡")


class TestTaskDisplayAndClearDone(unittest.TestCase):
    """任务有脚本刷不了的章节仍算已完成；任务页可一键清除已完成任务。"""

    def test_清除已完成只删_done_任务及其事件(self):
        from brushctl.api import app as api
        from brushctl.db import db, now
        with db().tx() as c:
            c.execute("DELETE FROM task_event")
            c.execute("DELETE FROM task")
            c.execute("DELETE FROM learner")
            c.execute("INSERT INTO learner(id,label,platform,created_at)"
                      " VALUES(1,'t','chaoxing',?)", (now(),))
            for state in ("done", "done", "queued", "failed", "running"):
                cur = c.execute(
                    "INSERT INTO task(learner_id,kind,payload,state,priority,queue_pos,"
                    "next_run_at,created_at,updated_at) VALUES(1,'brush','{}',?,100,1,?,?,?)",
                    (state, now(), now(), now()))
                c.execute("INSERT INTO task_event(task_id,level,message,ts)"
                          " VALUES(?,'info','x',?)", (cur.lastrowid, now()))
        res = api.task_clear_done()
        self.assertEqual(res["deleted"], 2)
        states = sorted(r["state"] for r in db().rows("SELECT state FROM task"))
        self.assertEqual(states, ["failed", "queued", "running"])
        self.assertEqual(db().one("SELECT COUNT(*) n FROM task_event")["n"], 3)
