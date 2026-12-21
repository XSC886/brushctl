"""视频中间弹题（.ans-videoquiz）作答链路的回归测试。

全部用假 frame，不碰浏览器：这一层最容易悄悄坏（页面改版、题型变化、
号池额度耗尽），而它坏了的表现又只是"视频卡住，45 秒后报 stalled"，
从日志上看很像网络问题。所以把判定逻辑单独钉住。
"""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from brushctl.farm import videoquiz


def fake_frame(**kw):
    """最小可用的 frame 替身：只需要 evaluate / locator。

    `evaluate=[a, b]` 按顺序返回（用完会 StopIteration，逼你数清楚调用次数）；
    `fixed=x` 则每次都返回 x —— probe 这种会被反复调用的用 fixed。
    """
    f = SimpleNamespace(url=kw.pop("url", "https://mooc1.chaoxing.com/ananas/modules/video"))
    seq = kw.pop("evaluate", None)
    fixed = kw.pop("fixed", None)
    f.evaluate = AsyncMock(return_value=fixed) if seq is None else AsyncMock(side_effect=seq)
    f.locator = Mock()
    return f


SNAP = {
    "text": "下列说法正确的是？",
    "options": [{"letter": "A", "text": "甲"}, {"letter": "B", "text": "乙"}],
    "title": "单选题",
    "has_img": False,
    "submit_visible": True,
    "continue_visible": False,
    "knowledge_back": False,
    "wrong": False,
    "sig": '["下列说法正确的是？",["甲","乙"]]',
}


class TestProbe(IsolatedAsyncioTestCase):
    async def test_no_quiz_returns_none(self):
        frame = fake_frame(fixed=None)
        self.assertIsNone(await videoquiz.probe(frame))

    async def test_probe_error_is_treated_as_no_quiz(self):
        frame = fake_frame()
        frame.evaluate = AsyncMock(side_effect=Exception("detached frame"))
        self.assertIsNone(await videoquiz.probe(frame))

    async def test_probe_returns_snapshot(self):
        frame = fake_frame(fixed=SNAP)
        got = await videoquiz.probe(frame)
        self.assertEqual(got["options"][0]["letter"], "A")
        self.assertEqual(got["title"], "单选题")


class TestMakeHook(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []

        async def answer_one(frame, **kw):
            self.calls.append(kw)
            return {"status": "correct"}

        self.patch = patch.object(videoquiz, "answer_one", answer_one)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    async def test_pause_without_quiz_does_not_consume_rounds(self):
        """缓冲/失焦导致的暂停不该烧掉弹题配额。"""
        frame = fake_frame(fixed=None)
        hook = videoquiz.make_hook(lambda: frame, max_rounds=2)
        for _ in range(5):
            r = await hook(frame)
            self.assertEqual(r["status"], "no_quiz")
        self.assertEqual(hook.state["rounds"], 0)
        self.assertEqual(hook.state["miss"], 5)
        self.assertEqual(self.calls, [])

    async def test_quiz_is_answered_and_counted(self):
        frame = fake_frame(fixed=SNAP)
        hook = videoquiz.make_hook(lambda: frame, max_rounds=3)
        r = await hook(frame)
        self.assertEqual(r["status"], "correct")
        self.assertEqual(hook.state["answered"], 1)
        self.assertEqual(hook.state["miss"], 0)
        self.assertEqual(len(self.calls), 1)

    async def test_miss_counter_resets_after_a_real_quiz(self):
        snap_frame = fake_frame(fixed=SNAP)
        none_frame = fake_frame(fixed=None)
        state = {"flip": 0}

        def frame_of():
            return snap_frame if state["flip"] else none_frame

        hook = videoquiz.make_hook(frame_of, max_rounds=3)
        await hook(none_frame)
        self.assertEqual(hook.state["miss"], 1)
        state["flip"] = 1
        await hook(snap_frame)
        self.assertEqual(hook.state["miss"], 0)

    async def test_give_up_after_max_rounds(self):
        frame = fake_frame(fixed=SNAP)
        hook = videoquiz.make_hook(lambda: frame, max_rounds=2)
        await hook(frame)
        await hook(frame)
        r = await hook(frame)
        self.assertEqual(r["status"], "give_up")
        self.assertIn("2", r["reason"])
        self.assertEqual(hook.state["rounds"], 2)

    async def test_missing_frame_is_reported_not_raised(self):
        hook = videoquiz.make_hook(lambda: None)
        r = await hook(fake_frame())
        self.assertEqual(r["status"], "no_frame")


class TestAnswerOne(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.substituted = []

        async def fake_solve(frame, qs, **kw):
            self.substituted.append(kw)
            return {1: "A"}

        self.patch_solve = patch.object(videoquiz.answer_mod, "solve_questions", fake_solve)
        self.patch_solve.start()
        self.addCleanup(self.patch_solve.stop)

    async def test_quiz_not_visible_skips(self):
        frame = fake_frame(fixed=None)
        r = await videoquiz.answer_one(frame)
        self.assertEqual(r["status"], "no_quiz")

    async def test_image_quiz_takes_screenshot(self):
        snap = dict(SNAP, has_img=True)
        frame = fake_frame(evaluate=[snap, {"clicked": "A", "ok": True}, {"status": "correct"}])
        shot = AsyncMock(return_value=b"\xff\xd8JPEG")
        with patch.object(videoquiz, "grab_image", shot), \
             patch.object(videoquiz, "wait_gone", AsyncMock(return_value={"status": "correct"})):
            r = await videoquiz.answer_one(frame, course_name="高等数学")
        self.assertEqual(r["status"], "correct")
        shot.assert_awaited()
        ov = self.substituted[0]["overrides"][1]
        self.assertEqual(ov["llmType"], "img")
        self.assertEqual(ov["questionFrom"], "video")

    async def test_plain_quiz_does_not_screenshot(self):
        frame = fake_frame(evaluate=[SNAP, {"ok": True}, {"status": "correct"}])
        shot = AsyncMock(return_value=None)
        with patch.object(videoquiz, "grab_image", shot), \
             patch.object(videoquiz, "wait_gone", AsyncMock(return_value={"status": "correct"})):
            await videoquiz.answer_one(frame)
        shot.assert_not_awaited()
