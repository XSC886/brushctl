"""核心逻辑回归测试（不碰浏览器、不碰真库）：`python -m unittest discover -s tests`

覆盖本轮优化里最容易被后续改动弄坏的不变量：
  * 号池 lease 到期必须自己回池（reap 不再是空壳）
  * with_pool 每个 lease 都必须归还，且只有额度/风控/掉线才换号
  * scheduler._finish 不能覆盖用户已经取消的状态
  * 事件表有保留策略、索引存在
  * save_config 只改目标键，不破坏 yaml 里的中文注释
  * uj() 对已经是 list/dict 的入参不再抛 TypeError
  * qbank 的索引/模糊匹配仍能命中
  * dxst 反代的屏蔽前缀真的生效
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import textwrap
import time
import inspect
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="brc_test_"))
_CFG = _TMP / "config.yaml"
_CFG.write_text(textwrap.dedent(f"""
    server:
      host: 127.0.0.1
      port: 8790
      token: ""            # 面板口令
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
      task_lease_seconds: 30
      platform_exclusive: false
""").lstrip(), encoding="utf-8")
os.environ["BRUSHCTL_CONFIG"] = str(_CFG)

from brushctl.config import get_config, save_config          # noqa: E402
from brushctl.db import db, now, prune_events, uj        # noqa: E402
from brushctl.pool.quota import AccountPool, NoAvailableAccount  # noqa: E402
from brushctl.protocol.client import DxstError, ERRNO_QUOTA  # noqa: E402
from brushctl.engine.scheduler import Scheduler              # noqa: E402
from brushctl.engine.tasks import _probe_allowed             # noqa: E402
from brushctl.gateway.dxst_proxy import _blocked             # noqa: E402
from brushctl.farm import qbank                              # noqa: E402
from brushctl.farm.qbank import key_of                       # noqa: E402
from brushctl.farm import quiz as quizmod                    # noqa: E402


def setUpModule() -> None:
    get_config()          # 让 _abs()/mkdir 先跑一遍
    db()


class TestUj(unittest.TestCase):
    def test_passthrough(self):
        self.assertEqual(uj([{"a": 1}], []), [{"a": 1}])
        self.assertEqual(uj({"a": 1}, {}), {"a": 1})

    def test_json_text(self):
        self.assertEqual(uj('[{"a": 1}]', []), [{"a": 1}])

    def test_bad_input(self):
        self.assertEqual(uj("", []), [])
        self.assertEqual(uj(None, []), [])
        self.assertEqual(uj("{oops", {"d": 1}), {"d": 1})


class TestPoolLease(unittest.TestCase):
    def setUp(self):
        with db().tx() as c:
            c.execute("DELETE FROM dx_account")
        self.pool = AccountPool()
        self.pool.add("a1", "DXUSS=1", uid="1")
        self.pool.add("a2", "DXUSS=2", uid="2")

    def test_pool_today_only_and_midnight(self):
        from unittest.mock import patch
        db().exec("UPDATE dx_account SET daily_used=197, daily_date='2026-12-12' WHERE label='a1'")
        db().exec("UPDATE dx_account SET daily_used=5, daily_date='2026-12-17' WHERE label='a2'")
        with patch('brushctl.pool.quota._today', return_value='2026-12-17'):
            for _ in range(2):
                self.assertEqual([r['daily_used'] for r in self.pool.list()], [0, 5])
                self.assertEqual(self.pool.stats()['used_today'], 5)
            self.assertEqual(db().one("SELECT daily_used FROM dx_account WHERE label='a1'")[0], 197)
            lease = self.pool.acquire()
            self.assertEqual(lease.label, 'a1')
            self.pool.release(lease, 0)
            self.assertEqual(self.pool.stats()['used_today'], 6)
            lease = self.pool.acquire()
        with patch('brushctl.pool.quota._today', return_value='2026-12-18'):
            self.assertEqual(self.pool.stats()['used_today'], 0)
            self.pool.release(lease, 0)
            self.assertEqual([r['daily_used'] for r in self.pool.list()], [1, 0])
            self.assertEqual(self.pool.stats()['used_today'], 1)

    def test_lease_expires_and_recycles(self):
        l1 = self.pool.acquire()
        self.pool.acquire()                        # 两个号都借出去了
        with self.assertRaises(NoAvailableAccount):
            self.pool.acquire()
        time.sleep(1.4)                            # lease_ttl_seconds: 1
        l2 = self.pool.acquire()                   # 过期后必须能再借到
        self.assertNotEqual(l1.lease_id, l2.lease_id)

    def test_stale_release_does_not_free_new_lease(self):
        l1 = self.pool.acquire()
        time.sleep(1.4)
        l2 = self.pool.acquire()                   # l1 已过期，同一个号被重新借出
        self.pool.release(l1, 0)                   # 旧租约迟到的归还：必须被忽略
        self.assertEqual(self.pool.stats()["inflight"], 1)
        self.pool.release(l2, 0)
        self.assertEqual(self.pool.stats()["inflight"], 0)

    def test_add_does_not_revive_dead(self):
        db().exec("UPDATE dx_account SET status='dead' WHERE label='a1'")
        self.pool.add("a1", "DXUSS=1", uid="1")    # 同一份 cookie 重导
        row = db().one("SELECT status FROM dx_account WHERE label='a1'")
        self.assertEqual(row["status"], "dead")
        self.pool.add("a1", "DXUSS=999", uid="1")  # cookie 变了才算新号
        row = db().one("SELECT status FROM dx_account WHERE label='a1'")
        self.assertEqual(row["status"], "active")

    def test_list_hides_cookies(self):
        row = self.pool.list()[0]
        self.assertNotIn("cookies", row)
        self.assertIn("cookie_count", row)

    def test_quota_exhausted_survives_reset_and_probe(self):
        """今日已被 4002 判过的号，重置/测活/重导都不能让它重新进轮转。

        这是 m01689 那个 bug 的核心：`userinfo` 的 energy 恒 20，老代码拿它判活，
        于是测活把打光的号置回 active，界面显示「剩余 20」，一搜又 4002。
        """
        lease = self.pool.acquire()
        self.pool.release(lease, ERRNO_QUOTA)      # 服务端亲口说打光了
        aid = lease.account_id
        self.assertTrue(self.pool.quota_spent(aid))

        # 模拟「重置」和「测活」把 status 硬改回 active
        self.pool.set_status(aid, "active", 0)
        db().exec("UPDATE dx_account SET daily_used=0 WHERE id=?", (aid,))
        # 只剩 a2 一个能借了：a1 必须被 quota_exhausted_at 拦住
        got = {self.pool.acquire().account_id}
        with self.assertRaises(NoAvailableAccount):
            self.pool.acquire()
        self.assertNotIn(aid, got)

    def test_quota_exhausted_clears_next_day(self):
        lease = self.pool.acquire()
        self.pool.release(lease, ERRNO_QUOTA)
        aid = lease.account_id
        # 往前挪一天，等价于「过了 00:00:05」
        db().exec("UPDATE dx_account SET quota_exhausted_at=? WHERE id=?",
                  (now() - 86400, aid))
        self.assertFalse(self.pool.quota_spent(aid))
        self.pool.set_status(aid, "active", 0)
        ids = {self.pool.acquire().account_id, self.pool.acquire().account_id}
        self.assertIn(aid, ids)

    def test_energy_does_not_gate_borrowing(self):
        """energy 只是展示值：哪怕它是 0，也不该影响能不能借。"""
        db().exec("UPDATE dx_account SET energy=0")
        self.assertEqual(self.pool.stats()["active"], 2)
        self.pool.acquire()
        self.pool.acquire()

    def test_list_reports_quota_spent_today(self):
        lease = self.pool.acquire()
        self.pool.release(lease, ERRNO_QUOTA)
        rows = {r["id"]: r for r in self.pool.list()}
        self.assertTrue(rows[lease.account_id]["quota_spent_today"])
        self.assertEqual(self.pool.stats()["quota_spent_today"], 1)


class TestWithPool(unittest.TestCase):
    def _ctx(self):
        class Ctx:
            pool = AccountPool()
            events: list = []
            payload: dict = {}

            def log(self, *a, **k):
                pass

            def progress(self, *a, **k):
                pass
        with db().tx() as c:
            c.execute("DELETE FROM dx_account")
        Ctx.pool.add("w1", "DXUSS=1")
        Ctx.pool.add("w2", "DXUSS=2")
        return Ctx()

    def test_success_releases(self):
        import asyncio
        from brushctl.engine.tasks import with_pool
        ctx = self._ctx()

        async def fn(lease):
            return "ok"
        self.assertEqual(asyncio.run(with_pool(ctx, fn, 3)), "ok")
        self.assertEqual(ctx.pool.stats()["inflight"], 0)

    def test_non_rotate_error_does_not_burn_accounts(self):
        import asyncio
        from brushctl.engine.tasks import with_pool
        ctx = self._ctx()
        calls = []

        async def fn(lease):
            calls.append(lease.label)
            raise DxstError(4999, "boom")
        with self.assertRaises(DxstError):
            asyncio.run(with_pool(ctx, fn, 3))
        self.assertEqual(len(calls), 1)            # 4999 不是轮转类错误，只试一个号
        self.assertEqual(ctx.pool.stats()["inflight"], 0)

    def test_quota_error_rotates_then_blocks(self):
        import asyncio
        from brushctl.engine.tasks import with_pool
        ctx = self._ctx()
        calls = []

        async def fn(lease):
            calls.append(lease.label)
            raise DxstError(ERRNO_QUOTA, "quota")
        with self.assertRaises(NoAvailableAccount):
            asyncio.run(with_pool(ctx, fn, 3))
        self.assertEqual(len(calls), 2)            # 两个号都试过
        self.assertEqual(ctx.pool.stats()["inflight"], 0)


class TestSchedulerState(unittest.TestCase):
    def setUp(self):
        with db().tx() as c:
            c.execute("DELETE FROM task")
        now = time.time()
        with db().tx() as c:
            c.execute("INSERT OR REPLACE INTO learner(id, label, platform, cookies,"
                      " extra, created_at) VALUES(1,'t','chaoxing','[]','{}',?)", (now,))
            c.execute("INSERT INTO task(kind, learner_id, payload, state, attempts,"
                      " created_at, updated_at, next_run_at, lease_owner, lease_until,"
                      " priority, queue_pos, progress)"
                      " VALUES('brush',1,'{}','running',1,?,?,?,?,?,0,1,'{}')",
                      (now, now, now, "me:1", now + 30))
        self.tid = db().one("SELECT id FROM task")["id"]
        self.sched = Scheduler()
        # _finish 现在带 `AND lease_owner=?` 前置条件（只允许 owner 落状态），
        # 所以要把这条任务改成「本调度器持有」—— 这正是它跑起来时的真实状态。
        db().exec("UPDATE task SET lease_owner=? WHERE id=?", (self.sched.owner, self.tid))

    def test_delete_learner_with_history_preserves_course(self):
        from fastapi import HTTPException
        from brushctl.api.app import learner_del

        cur = db().exec("INSERT INTO course(learner_id, platform, ext_id, name)"
                        " VALUES(1,'chaoxing','delete-test','离线课程')")
        self.addCleanup(db().exec, "DELETE FROM course WHERE id=?", (cur.lastrowid,))
        with self.assertRaises(HTTPException) as raised:
            learner_del(1)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertIsNotNone(db().one("SELECT id FROM course WHERE id=?", (cur.lastrowid,)))
        self.assertIsNotNone(db().one("SELECT id FROM learner WHERE id=1"))

    def test_incomplete_result_persists_and_counts_confirmed_chapters(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from brushctl.api.app import progress

        ctx = SimpleNamespace(task_id=self.tid, kind="brush", events=[],
                              slot=SimpleNamespace(start=AsyncMock()))
        result = {"total": 4, "completed": 1, "left": 3}
        asyncio.run(self.sched._execute({"attempts": 1}, ctx, AsyncMock(return_value=result)))
        row = db().one("SELECT state, last_error, progress FROM task WHERE id=?", (self.tid,))
        # 有章节没刷完也记为已完成（不再整条任务失败重刷），并注明失败/跳过章数
        self.assertEqual(row["state"], "done")
        self.assertEqual(row["last_error"], "已完成（失败/跳过 3 章）")
        self.assertEqual(uj(row["progress"])["result"], result)
        summary = progress()[0]
        self.assertEqual((summary["chapters_done"], summary["chapters_total"],
                          summary["percent"], summary["done_tasks"]), (1, 4, 25, 0))

    def test_cancel_stops_local_task_and_rejects_late_progress(self):
        from importlib import import_module
        from unittest.mock import patch
        from brushctl.engine.tasks import TaskCtx

        api = import_module("brushctl.api.app")

        async def run():
            runner = asyncio.create_task(asyncio.sleep(60))
            self.sched._by_task[self.tid] = runner
            with patch.object(api, "scheduler", self.sched):
                self.assertTrue((await api.task_cancel(self.tid))["stopped"])
            with self.assertRaises(asyncio.CancelledError):
                await runner
            ctx = TaskCtx(self.tid, "brush", {}, {}, None, None, live=True,
                          lease_owner=self.sched.owner)
            ctx.progress({"percent": 100})

        asyncio.run(run())
        row = db().one("SELECT state, progress FROM task WHERE id=?", (self.tid,))
        self.assertEqual((row["state"], uj(row["progress"])), ("cancelled", {}))

    def test_overview_uses_confirmed_count_for_running_and_legacy_results(self):
        from brushctl.api.app import progress

        for state, snapshot, expected in (
            ("running", {"index": 4, "total": 4, "completed": 0}, (0, 4, 0)),
            ("done", {"result": {"total": 4, "left": 1}}, (3, 4, 0)),
            ("done", {"result": {"total": 4}}, (4, 4, 1)),
        ):
            with self.subTest(state=state, snapshot=snapshot):
                db().exec("UPDATE task SET state=?, progress=? WHERE id=?",
                          (state, json.dumps(snapshot), self.tid))
                summary = progress()[0]
                self.assertEqual((summary["chapters_done"], summary["chapters_total"],
                                  summary["done_tasks"]), expected)

    def test_shutdown_only_requeues_owned_running_tasks(self):
        from unittest.mock import AsyncMock, patch

        async def run():
            started = asyncio.Event()

            async def dispatch():
                started.set()

            with patch.object(self.sched.slots, "start_all", AsyncMock()), \
                 patch.object(self.sched.slots, "stop_all", AsyncMock()) as stop_slots, \
                 patch.object(self.sched, "_dispatch_due", side_effect=dispatch):
                runner = asyncio.create_task(self.sched.start())
                await asyncio.wait_for(started.wait(), timeout=3)
                self.sched.stop()
                await asyncio.wait_for(runner, timeout=3)
                stop_slots.assert_awaited_once()

        db().exec("""INSERT INTO task(kind, learner_id, payload, state,
                     created_at, updated_at, next_run_at, lease_owner, lease_until)
                     VALUES('brush',1,'{}','running',?,?,?,'another-worker',?)""",
                  (now(), now(), now(), now() + 60))
        asyncio.run(run())
        states = {r["lease_owner"]: r["state"] for r in db().rows("SELECT state, lease_owner FROM task")}
        self.assertEqual(states, {None: "queued", "another-worker": "running"})

    def test_finish_cannot_override_cancelled(self):
        db().exec("UPDATE task SET state='cancelled' WHERE id=?", (self.tid,))
        self.sched._finish(self.tid, "done", None, {"x": 1}, [])
        state = db().one("SELECT state FROM task WHERE id=?", (self.tid,))["state"]
        self.assertEqual(state, "cancelled")

    def test_finish_writes_when_running(self):
        self.sched._finish(self.tid, "done", None, {"x": 1}, [])
        row = db().one("SELECT state, lease_owner, lease_until FROM task WHERE id=?",
                       (self.tid,))
        self.assertEqual(row["state"], "done")
        self.assertIsNone(row["lease_owner"])
        self.assertEqual(row["lease_until"], 0)

    def test_renew_lease_requires_ownership(self):
        db().exec("UPDATE task SET lease_owner=? WHERE id=?", (self.sched.owner, self.tid))
        self.assertTrue(self.sched._renew_lease(self.tid))
        db().exec("UPDATE task SET lease_owner='other' WHERE id=?", (self.tid,))
        self.assertFalse(self.sched._renew_lease(self.tid))

    def test_reap_returns_local_expired_tasks_and_requeues_them(self):
        db().exec("UPDATE task SET lease_owner=?, lease_until=? WHERE id=?",
                  (self.sched.owner, now() - 1, self.tid))
        self.assertEqual(self.sched.reap(), [self.tid])
        row = db().one("SELECT state, lease_owner, lease_until FROM task WHERE id=?", (self.tid,))
        self.assertEqual(tuple(row), ("queued", None, 0))

    def test_runner_renews_lease_while_waiting_for_slot(self):
        from unittest.mock import AsyncMock, patch

        async def run():
            waiting = asyncio.Event()
            self.sched.cfg.task_lease_seconds = 0.3

            async def acquire():
                waiting.set()
                await asyncio.Future()

            self.sched.slots.acquire = acquire
            with patch("brushctl.engine.scheduler.REGISTRY", {"brush": AsyncMock()}), patch.object(self.sched, "_renew_lease", return_value=True) as renew:
                runner = asyncio.create_task(self.sched._run_one({
                    "id": self.tid, "learner_id": 1, "kind": "brush", "payload": "{}",
                }))
                await asyncio.wait_for(waiting.wait(), timeout=1)
                # 心跳在等待 slot 时运行并更新租约。
                await asyncio.sleep(0.16)
                runner.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await runner
                self.assertGreaterEqual(renew.call_count, 2)  # 启动前校验 + 等待期续租

        asyncio.run(run())


class TestPlatformExclusive(unittest.TestCase):
    """platform_exclusive=false 时，同一批里两个同平台学习者都该领到。

    以前 `busy_platforms.add(plat)` 写在 `if self.cfg.platform_exclusive:` 外面，
    关掉互斥也照样每轮只领一个同平台任务（下一个要等 poll_interval 后的下一轮）。
    """

    def setUp(self):
        with db().tx() as c:
            c.execute("DELETE FROM task")
            c.execute("DELETE FROM learner")
        t = time.time()
        with db().tx() as c:
            for lid in (11, 12):
                c.execute("INSERT INTO learner(id, label, platform, cookies, extra,"
                          " created_at) VALUES(?,?,'chaoxing','[]','{}',?)",
                          (lid, f"L{lid}", t))
                c.execute("INSERT INTO task(kind, learner_id, payload, state, attempts,"
                          " created_at, updated_at, next_run_at, lease_owner, lease_until,"
                          " priority, queue_pos, progress)"
                          " VALUES('brush',?,'{}','queued',0,?,?,?,NULL,0,0,1,'{}')",
                          (lid, t, t, t))
        self.sched = Scheduler()

    def _reset(self):
        db().exec("UPDATE task SET state='queued', lease_owner=NULL, lease_until=0")

    def test_both_claimed_when_not_exclusive(self):
        self.sched.cfg.platform_exclusive = False
        self.assertEqual(len(self.sched._claim_due(2)), 2)

    def test_attempts_count_handler_starts_not_claims_or_reaps(self):
        self.sched.cfg.platform_exclusive = False
        claimed = self.sched._claim_due(1)[0]
        self.assertEqual(claimed["attempts"], 0)
        self.sched._release_owned_tasks()
        claimed = self.sched._claim_due(1)[0]
        self.assertEqual(claimed["attempts"], 0)
        self.assertTrue(self.sched._begin_attempt(claimed["id"]))
        self.assertEqual(db().one("SELECT attempts FROM task WHERE id=?", (claimed["id"],))["attempts"], 1)
        db().exec("UPDATE task SET lease_until=0 WHERE id=?", (claimed["id"],))
        self.sched.reap()
        claimed = self.sched._claim_due(1)[0]
        self.assertEqual(claimed["attempts"], 1)

    def test_claim_respects_capacity_and_leaves_attempts_untouched(self):
        self.sched.cfg.platform_exclusive = False
        self.assertEqual(self.sched._claim_due(0), [])
        self.assertEqual(len(self.sched._claim_due(1)), 1)
        rows = db().rows("SELECT state, attempts FROM task ORDER BY id")
        self.assertEqual([tuple(r) for r in rows], [("running", 0), ("queued", 0)])

    def test_busy_queue_head_does_not_starve_other_learner(self):
        self.sched.cfg.platform_exclusive = False
        db().exec("UPDATE task SET state='running' WHERE learner_id=11")
        with db().tx() as c:
            c.executemany("""INSERT INTO task(kind, learner_id, payload, state, priority,
                            created_at, updated_at, next_run_at)
                            VALUES('brush',11,'{}','queued',-1,?,?,?)""",
                          [(now(), now(), now())] * 55)
        claimed = self.sched._claim_due(1)
        self.assertEqual([r["learner_id"] for r in claimed], [12])

    def test_locally_unwinding_task_still_holds_learner(self):
        self.sched.cfg.platform_exclusive = False
        tid = db().one("SELECT id FROM task WHERE learner_id=11")["id"]
        claimed = self.sched._claim_due(2, (tid,))
        self.assertEqual([r["learner_id"] for r in claimed], [12])

    def test_only_one_claimed_when_exclusive(self):
        self.sched.cfg.platform_exclusive = True
        self.assertEqual(len(self.sched._claim_due(2)), 1)
        self._reset()
        self.assertEqual(len(self.sched._claim_due(2)), 1)


class TestEvents(unittest.TestCase):
    def test_indexes_exist(self):
        rows = db().rows("SELECT name FROM sqlite_master WHERE type='index'"
                         " AND tbl_name='task_event'")
        names = {r["name"] for r in rows}
        self.assertIn("idx_event_task", names)
        self.assertIn("idx_event_ts", names)

    def test_prune_by_age(self):
        with db().tx() as c:
            c.execute("DELETE FROM task_event")
            old = time.time() - 10 * 86400
            c.executemany("INSERT INTO task_event(task_id, ts, level, code, message, data)"
                          " VALUES(?,?,'info','','msg','{}')",
                          [(9001, old)] * 5 + [(9001, time.time())] * 3)
        removed = prune_events(keep_days=3.0, keep_rows=20000)
        self.assertEqual(removed, 5)
        self.assertEqual(db().one("SELECT COUNT(*) n FROM task_event")["n"], 3)

    def test_prune_by_rows(self):
        with db().tx() as c:
            c.execute("DELETE FROM task_event")
            t = time.time()
            c.executemany("INSERT INTO task_event(task_id, ts, level, code, message, data)"
                          " VALUES(?,?,'info','','msg','{}')",
                          [(9002, t)] * 40)
        prune_events(keep_days=3.0, keep_rows=1000)   # 下限 1000，不该删
        self.assertEqual(db().one("SELECT COUNT(*) n FROM task_event")["n"], 40)


class TestConfigSave(unittest.TestCase):
    def test_preserves_comments_and_rewrites(self):
        p = _TMP / "cfg_save.yaml"
        p.write_text(textwrap.dedent("""
            server:
              host: 127.0.0.1
              port: 8787
              token: ""            # 面板口令
            farm:
              slots: 4             # 浏览器槽位数
              headless: true
            scheduler:
              poll_interval: 2.0
              platform_exclusive: false   # 平台互斥
            dxst:
              vc: 1181
        """).lstrip(), encoding="utf-8")
        cfg = get_config()
        cfg.farm.slots = 2
        cfg.farm.headless = False
        cfg.server.token = "abc"
        save_config(cfg, p)
        txt = p.read_text(encoding="utf-8")
        self.assertEqual(__import__('yaml').safe_load(txt)["server"]["token"], "abc")
        self.assertIn("slots: 2", txt)
        self.assertIn("headless: false", txt)
        # 注释必须还在，且新键要落在 scheduler 段里而不是跑到 dxst 下面
        self.assertIn("# 面板口令", txt)
        self.assertIn("# 浏览器槽位数", txt)
        sched = txt.split("scheduler:", 1)[1].split("dxst:", 1)[0]
        self.assertIn("platform_exclusive", sched)
        self.assertNotIn("platform_exclusive", txt.split("dxst:", 1)[1])

    def test_token_round_trips_yaml_special_characters(self):
        import yaml
        p = _TMP / "cfg_token.yaml"
        p.write_text('server:\n  token: \'\' # keep comment\nfarm:\n  slots: 4\n', encoding="utf-8")
        p.write_text('server:\n  token: \'quote"slash\\hash#\' # keep comment\nfarm:\n  slots: 4\n', encoding="utf-8")
        cfg = get_config()
        for token in ('quote"slash\\hash#', "colon: value", "line\nbreak"): 
            cfg.server.token = token
            save_config(cfg, p)
            loaded = yaml.safe_load(p.read_text(encoding="utf-8"))
            self.assertEqual(loaded["server"]["token"], token)
            self.assertIn("# keep comment", p.read_text(encoding="utf-8")) if "quote" in token else None

    def test_atomic_save_preserves_original_on_replace_failure(self):
        from unittest.mock import patch
        p = _TMP / "cfg_atomic.yaml"
        original = "server:\n  token: old # keep\n"
        p.write_text(original, encoding="utf-8")
        cfg = get_config()
        cfg.server.token = "new"
        with patch.object(Path, "replace", side_effect=OSError("fixture")):
            with self.assertRaises(OSError):
                save_config(cfg, p)
        self.assertEqual(p.read_text(encoding="utf-8"), original)

    def test_inserts_missing_key_into_right_section(self):
        p = _TMP / "cfg_ins.yaml"
        p.write_text(textwrap.dedent("""
            farm:
              slots: 4
            scheduler:
              poll_interval: 2.0
            dxst:
              vc: 1181
        """).lstrip(), encoding="utf-8")
        cfg = get_config()
        save_config(cfg, p)
        txt = p.read_text(encoding="utf-8")
        sched = txt.split("scheduler:", 1)[1].split("dxst:", 1)[0]
        self.assertIn("task_lease_seconds", sched)
        self.assertNotIn("task_lease_seconds", txt.split("dxst:", 1)[1])


class TestQbank(unittest.TestCase):
    def setUp(self):
        self.tmp = _TMP / "bank.json"
        self._orig = qbank.BANK_PATH
        qbank.BANK_PATH = self.tmp
        qbank.reset_for_tests()

    def tearDown(self):
        qbank.BANK_PATH = self._orig
        qbank.reset_for_tests()

    def test_put_get_and_fuzzy(self):
        opts = [{"letter": "A", "text": "资产等于负债加所有者权益"},
                {"letter": "B", "text": "资产等于负债减所有者权益"}]
        qbank.put("1、资产负债表的基本等式是什么？", "A", 0, options=opts)
        # 精确
        hit = qbank.get("资产负债表的基本等式是什么？", 0, opts)
        self.assertEqual(hit, "A")
        # 模糊（换了题号 + 多了空格）
        hit2 = qbank.get("2. 资产负债表的基本等式是什么 ？", 0, opts)
        self.assertEqual(hit2, "A")

    def test_bare_letter_rejected(self):
        """只存字母、没有选项文本的条目一律拒绝入库（纯干扰项）。"""
        self.assertFalse(qbank.put("下列最不可能作为货币的是", "B"))
        self.assertFalse(qbank.put("货币执行支付手段职能的特点是", "C", 0))
        # 判断题不受影响：true/false 本身就没有选项
        self.assertTrue(qbank.put("货币是固定充当一般等价物的商品", "true", 3))
        self.assertEqual(qbank.get("货币是固定充当一般等价物的商品", 3), "true")

    def test_bare_letter_in_file_ignored(self):
        """老题库里的裸字母条目读出来也不参与匹配（不能靠旧顺序瞎猜）。"""
        self.tmp.write_text(json.dumps({
            key_of("下列最不可能作为货币的是"):
                {"answer": "B", "qtype": 0, "q": "下列最不可能作为货币的是", "src": "old"},
        }, ensure_ascii=False), "utf-8")
        qbank.reset_for_tests()
        self.assertIsNone(qbank.get("下列最不可能作为货币的是", 0))

    def test_index_invalidated_on_put(self):
        o1 = [{"letter": "A", "text": "第一个选项文本内容"},
              {"letter": "B", "text": "第二个选项文本内容"}]
        qbank.put("第一个题目内容足够长了吧", "A", 0, options=o1)
        self.assertEqual(qbank.get("第一个题目内容足够长了吧", 0, o1), "A")
        o2 = [{"letter": "A", "text": "第三个选项文本内容"},
              {"letter": "C", "text": "第四个选项文本内容"}]
        qbank.put("第二个完全不同的题目内容啊", "C", 0, options=o2)
        self.assertEqual(qbank.get("第二个完全不同的题目内容啊", 0, o2), "C")
        self.assertEqual(qbank.get("第一个题目内容足够长了吧", 0, o1), "A")

    def test_save_is_atomic(self):
        o = [{"letter": "A", "text": "选项甲的内容"},
             {"letter": "B", "text": "选项乙的内容"}]
        qbank.put("原子写入测试题目内容哈", "A", 0, options=o)
        self.assertTrue(self.tmp.exists())
        self.assertFalse(self.tmp.with_suffix(".json.tmp").exists())

    def test_answer_remapped_when_options_reordered(self):
        """老师调换选项顺序后，旧答案要按选项文本重新定位。"""
        stored = [{"letter": "A", "text": "金银复本位制"},
                  {"letter": "B", "text": "金本位制"}]
        qbank.put("货币制度经历了哪几种本位制形态", "B", 0,
                  source="t", options=stored)
        # 库里存的是选项原文，不是字母
        self.assertEqual(qbank.browse(q="货币制度")["items"][0]["answer"], "金本位制")
        # 这次卷子把两项前后换了位：金本位制成了 A
        now = [{"letter": "A", "text": "金本位制"},
               {"letter": "B", "text": "金银复本位制"}]
        self.assertEqual(qbank.get("货币制度经历了哪几种本位制形态", 0, now), "A")
        # 不传选项就定不了字母 -> 当没查到（不再按旧顺序瞎猜）
        self.assertIsNone(qbank.get("货币制度经历了哪几种本位制形态", 0))

    def test_multi_answer_stored_as_option_text(self):
        """多选题存多个选项原文，换序后仍能定位。"""
        stored = [{"letter": "A", "text": "金银复本位制"},
                  {"letter": "B", "text": "金本位制"},
                  {"letter": "C", "text": "金块本位制"}]
        qbank.put("货币制度经历了哪几种本位制形态", "AC", 1,
                  source="t", options=stored)
        self.assertEqual(qbank.browse(q="货币制度")["items"][0]["answer"],
                         "金银复本位制｜金块本位制")
        now = [{"letter": "A", "text": "金块本位制"},
               {"letter": "B", "text": "金银复本位制"},
               {"letter": "C", "text": "金本位制"}]
        self.assertEqual(qbank.get("货币制度经历了哪几种本位制形态", 1, now), "AB")

    def test_migrate_letters_to_text(self):
        """老题库的字母条目就地换成选项原文。"""
        self.tmp.write_text(json.dumps({
            "k1": {"answer": "B", "qtype": 0, "q": "老条目题干内容",
                   "src": "old", "options": [{"letter": "A", "text": "金银复本位制"},
                                             {"letter": "B", "text": "金本位制"}]},
            "k2": {"answer": "true", "qtype": 3, "q": "判断题题干", "src": "old"},
        }, ensure_ascii=False), "utf-8")
        qbank.reset_for_tests()
        self.assertEqual(qbank.migrate_letters(), 1)
        got = {v["q"]: v["answer"] for v in json.loads(self.tmp.read_text("utf-8")).values()}
        self.assertEqual(got["老条目题干内容"], "金本位制")
        self.assertEqual(got["判断题题干"], "true")

    def test_fill_answer_stored_as_text(self):
        """填空题的答案不能被当成字母。"""
        self.assertEqual(qbank._normalize("价值尺度、流通手段", 2),
                         "价值尺度、流通手段")
        # 含字母 A 的填空答案也不能变成 "A"
        self.assertEqual(qbank._normalize("A类资产", 2), "A类资产")
        qbank.put("货币的职能包括哪些", "价值尺度、流通手段", 2)
        self.assertEqual(qbank.get("货币的职能包括哪些", 2), "价值尺度、流通手段")

class TestQbankBrowse(unittest.TestCase):
    """面板上的题库工具：浏览、搜索、删条目。"""

    def setUp(self):
        self.tmp = _TMP / "bank_browse.json"
        self._orig = qbank.BANK_PATH
        qbank.BANK_PATH = self.tmp
        qbank.reset_for_tests()
        self.o = [{"letter": "A", "text": "金银复本位制"},
                  {"letter": "B", "text": "金本位制"}]
        qbank.put("货币制度经历了哪几种本位制形态", "B", 0, source="t1", options=self.o)
        qbank.put("货币政策的中介目标是什么", "A", 0, source="t2", options=self.o)
        qbank.put("货币是固定充当一般等价物的商品", "true", 3, source="t3")

    def tearDown(self):
        qbank.BANK_PATH = self._orig
        qbank.reset_for_tests()

    def test_browse_lists_everything_newest_first(self):
        d = qbank.browse()
        self.assertEqual(d["total"], 3)
        self.assertEqual(d["count"], 3)
        # 后写进去的排在前面
        self.assertEqual(d["items"][0]["q"], "货币是固定充当一般等价物的商品")
        self.assertEqual(d["items"][0]["kind"], "判断")

    def test_browse_oldest_first(self):
        d = qbank.browse(order="old")
        self.assertEqual(d["items"][0]["q"], "货币制度经历了哪几种本位制形态")

    def test_browse_paging(self):
        first = qbank.browse(limit=2, offset=0)
        self.assertEqual(len(first["items"]), 2)
        self.assertEqual(first["total"], 3)
        second = qbank.browse(limit=2, offset=2)
        self.assertEqual(len(second["items"]), 1)
        self.assertNotEqual(first["items"][0]["key"], second["items"][0]["key"])

    def test_browse_search_hits_stem_answer_and_source(self):
        self.assertEqual(qbank.browse(q="货币政策")["total"], 1)
        # 关键词带题号也要能中（题干是归一化过的）
        self.assertEqual(qbank.browse(q="1、货币制度")["total"], 1)
        # 来源同样可搜
        self.assertEqual(qbank.browse(q="t2")["total"], 1)
        self.assertEqual(qbank.browse(q="查无此题")["total"], 0)

    def test_drop_removes_only_named_keys(self):
        key = qbank.browse(q="货币政策")["items"][0]["key"]
        self.assertEqual(qbank.drop([key]), 1)
        self.assertEqual(qbank.stats()["count"], 2)
        self.assertIsNone(qbank.get("货币政策的中介目标是什么", 0, self.o))
        self.assertEqual(qbank.drop([key]), 0)          # 幂等
        self.assertEqual(qbank.drop([]), 0)
        self.assertEqual(qbank.drop(["不存在的键"]), 0)

    def test_drop_bare_cleans_legacy_noise(self):
        self.tmp.write_text(json.dumps({
            key_of("下列最不可能作为货币的是"):
                {"answer": "B", "qtype": 0, "q": "下列最不可能作为货币的是", "src": "old"},
            key_of("货币是固定充当一般等价物的商品"):
                {"answer": "true", "qtype": 3, "q": "货币是固定充当一般等价物的商品", "src": "t3"},
        }, ensure_ascii=False), "utf-8")
        qbank.reset_for_tests()
        self.assertEqual(qbank.stats()["bare"], 1)
        self.assertEqual(qbank.drop_bare(), 1)
        # 判断题不该被当成裸字母清掉
        self.assertEqual(qbank.stats()["count"], 1)
        self.assertEqual(qbank.get("货币是固定充当一般等价物的商品", 3), "true")

    def test_stats_reports_bare_count(self):
        self.assertEqual(qbank.stats()["bare"], 0)
        self.assertIn("bank_browse.json", qbank.stats()["path"])


class TestProfiles(unittest.TestCase):
    """浏览器档案的体积统计与清理。"""

    def setUp(self):
        from brushctl.api import profiles
        self.p = profiles
        self.root = _TMP / "profiles"
        self.logins = _TMP / "logins"
        for base in (self.root, self.logins):
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)
            base.mkdir(parents=True)
        profiles.invalidate()

    def _make(self, base: Path, name: str, cache_files: int = 2) -> Path:
        d = base / name
        (d / "Default" / "Cache").mkdir(parents=True, exist_ok=True)
        (d / "Default" / "Cache" / "data_0").write_bytes(b"x" * 100 * cache_files)
        (d / "Default" / "Cookies").write_bytes(b"c" * 10)   # 登录态，绝不能删
        return d

    def test_list_separates_cache_from_login_state(self):
        self._make(self.root, "slot0")
        self._make(self.logins, "chaoxing-acc")
        d = self.p.list_profiles()
        by_name = {i["name"]: i for i in d["items"]}
        self.assertEqual(d["count"], 2)
        self.assertEqual(by_name["slot0"]["kind"], "profile")
        self.assertEqual(by_name["chaoxing-acc"]["kind"], "login")
        # Cookies 10 字节不能算进缓存
        self.assertEqual(by_name["slot0"]["cache_bytes"], 200)
        self.assertEqual(by_name["slot0"]["bytes"], 210)

    def test_in_use_marks_without_rescan(self):
        self._make(self.root, "slot1")
        d = self.p.list_profiles({"slot1": "槽位正在开浏览器"})
        self.assertEqual(d["items"][0]["in_use"], "槽位正在开浏览器")
        # 占用状态变化不该被 TTL 快照吃掉
        d2 = self.p.list_profiles({})
        self.assertEqual(d2["items"][0]["in_use"], "")

    def test_clean_cache_keeps_cookies(self):
        d = self._make(self.root, "probe-1")
        r = self.p.clean(["probe-1"], "cache")
        self.assertEqual(r["ok"], ["probe-1"])
        self.assertEqual(r["freed"], 200)
        self.assertTrue((d / "Default" / "Cookies").exists())
        self.assertFalse((d / "Default" / "Cache").exists())

    def test_clean_all_wipes_and_recreates(self):
        d = self._make(self.root, "probe-2")
        r = self.p.clean(["probe-2"], "all")
        self.assertEqual(r["ok"], ["probe-2"])
        self.assertTrue(d.is_dir())
        self.assertEqual(list(d.iterdir()), [])

    def test_clean_refuses_in_use_and_reports_missing(self):
        self._make(self.root, "slot2")
        r = self.p.clean(["slot2"], "cache", {"slot2": "槽位正在开浏览器"})
        self.assertEqual(r["ok"], [])
        self.assertEqual(r["failed"][0]["name"], "slot2")
        self.assertIn("正在使用", r["failed"][0]["err"])
        r2 = self.p.clean(["nope"], "cache")
        self.assertEqual(r2["failed"][0]["err"], "找不到这个档案")

    def test_clean_rejects_unknown_mode_and_empty(self):
        self._make(self.root, "probe-3")
        self.assertEqual(self.p.clean(["probe-3"], "delete")["ok"], [])
        self.assertTrue(self.p.clean([], "cache")["failed"])


class TestProbeGate(unittest.TestCase):
    """试交闸门：只有确认还剩重做机会才允许试交。"""

    def test_once_only_page_blocks_probe(self):
        ok, why = _probe_allowed({"once": True, "hasRedo": True, "left": 5})
        self.assertFalse(ok)
        self.assertIn("只能提交一次", why)

    def test_single_attempt_left_blocks_probe(self):
        for left in (0, 1):
            ok, _ = _probe_allowed({"once": False, "hasRedo": True, "left": left})
            self.assertFalse(ok, f"left={left} 不该放行")

    def test_two_attempts_left_allows_probe(self):
        ok, why = _probe_allowed({"once": False, "hasRedo": True, "left": 2})
        self.assertTrue(ok)
        self.assertIn("2", why)

    def test_unknown_left_with_redo_button_allows(self):
        ok, _ = _probe_allowed({"once": False, "hasRedo": True, "left": None})
        self.assertTrue(ok)

    def test_unknown_left_without_redo_blocks(self):
        ok, _ = _probe_allowed({"once": False, "hasRedo": False, "left": None})
        self.assertFalse(ok)


class TestSplitPlan(unittest.TestCase):
    """选项型和填空型必须分开填，否则填空题永远填不上。"""

    def test_split(self):
        qs = [quizmod.Question(qid="q1", qtype=0, stem="选一个",
                               options=[{"data": "A", "letter": "A",
                                         "text": "x", "raw": "x"}]),
              quizmod.Question(qid="q2", qtype=2, stem="填空")]
        picks, texts = quizmod.split_plan(qs, {"q1": "A", "q2": "价值尺度"})
        self.assertEqual(picks, {"q1": "A"})
        self.assertEqual(texts, {"q2": "价值尺度"})

    def test_plan_from_letters_keeps_text(self):
        qs = [quizmod.Question(qid="q2", qtype=2, stem="填空")]
        self.assertEqual(quizmod.plan_from_letters(qs, {1: "价值尺度"}),
                         {"q2": "价值尺度"})


class TestGuessLetters(unittest.TestCase):
    """空着的客观题必须猜一个，否则交卷被「未做完」弹窗拦住。

    实测 6.1 安全还是不安全：接口对单选题回幻觉答案 `系统` → letter_of() 拿不到
    字母 → 那一题留空 → toadd() 弹「您还有未做完的 单选题」→ 我们点 popno 中止
    → 整卷交不上 → 这一节的任务点永远不绿（40 节里就差这一节）。
    """

    def _q(self, qid, qtype, letters):
        return quizmod.Question(
            qid=qid, qtype=qtype, stem=f"题{qid}",
            options=[{"data": x, "letter": x, "text": x, "raw": x} for x in letters])

    def test_choice_questions_get_first_option(self):
        qs = [self._q("q1", 0, ["A", "B", "C"]),
              self._q("q2", 1, ["A", "B", "C", "D"]),
              self._q("q3", 3, ["true", "false"])]
        got = quizmod.guess_letters(qs, {})
        self.assertEqual(got, {1: "A", 2: "A", 3: "true"})

    def test_known_answers_untouched(self):
        qs = [self._q("q1", 0, ["A", "B"]), self._q("q2", 0, ["A", "B"])]
        self.assertEqual(quizmod.guess_letters(qs, {1: "B"}), {2: "A"})

    def test_free_text_not_guessed(self):
        # 填空/简答/论述猜了也是错的，还掩盖「未做完」的提示价值
        qs = [self._q("q1", 2, []), self._q("q2", 4, [])]
        self.assertEqual(quizmod.guess_letters(qs, {}), {})

    def test_empty_options_skipped(self):
        qs = [quizmod.Question(qid="q1", qtype=0, stem="没选项")]
        self.assertEqual(quizmod.guess_letters(qs, {}), {})


class TestGuessSwitch(unittest.TestCase):
    """猜答案不是独立开关，它就是「缺答案先试交」的第一步。

    用户要求只保留「缺答案先试交」一个选项；猜答案（试交前给空着的选择题
    随便点一个，好让学习通判分、成绩页才吐正确答案）必须挂在它下面。
    """

    def test_probe_switch_gates_submit(self):
        from brushctl.engine import tasks as T
        src = inspect.getsource(T._quiz_from_frame)
        self.assertIn('ctx.payload.get("quiz_probe_first")', src)
        self.assertIn("probe_off", src)

    def test_probe_gate_precedes_submit(self):
        from brushctl.engine import tasks as T
        src = inspect.getsource(T._quiz_from_frame)
        self.assertLess(src.index('ctx.payload.get("quiz_probe_first")'),
                        src.index("await _quiz_do_submit("))

    def test_no_orphan_guess_flag(self):
        # 不允许再冒出 guess_blank 这种第二开关
        import pathlib
        for f in ("brushctl/web/app.js", "brushctl/web/index.html",
                  "brushctl/api/app.py", "brushctl/engine/tasks.py"):
            self.assertNotIn("guess_blank", pathlib.Path(f).read_text(encoding="utf-8"), f)
            self.assertNotIn("task-guess", pathlib.Path(f).read_text(encoding="utf-8"), f)

    def test_probe_round_guesses_all_choice_questions(self):
        # 试交那一轮必须给每道选择题都点上，否则交卷会被「未做完」拦下
        from brushctl.engine import tasks as T
        src = inspect.getsource(T._quiz_probe_round)
        self.assertIn("q.letters[0]", src)


class TestSettingsPersistence(unittest.TestCase):
    def test_failed_disk_save_leaves_runtime_config_unchanged(self):
        from copy import deepcopy
        from unittest.mock import patch
        from fastapi import HTTPException
        from brushctl.api import app as api
        before = deepcopy(get_config())
        incoming = api.SettingsIn(headless=not before.farm.headless,
                                  slots=before.farm.slots + 1,
                                  token="new-token")
        with patch.object(api, "save_config", side_effect=OSError("fixture")):
            with self.assertRaises(HTTPException) as raised:
                api.set_settings(incoming)
        self.assertEqual(raised.exception.status_code, 500)
        self.assertEqual(get_config().farm.headless, before.farm.headless)
        self.assertEqual(get_config().farm.slots, before.farm.slots)
        self.assertEqual(get_config().server.token, before.server.token)


class TestProxyBlocked(unittest.TestCase):
    def test_blocked_prefixes(self):
        self.assertTrue(_blocked("session/login"))
        self.assertTrue(_blocked("session"))
        self.assertTrue(_blocked("dxkits/aisearch/pc/upload"))
        self.assertFalse(_blocked("dxapp/pc/userinfo"))


class TestCookieDomain(unittest.TestCase):
    def test_root_domains(self):
        from brushctl.farm.browser import _cookie_domain
        self.assertEqual(_cookie_domain("mooc1.chaoxing.com"), ".chaoxing.com")
        self.assertEqual(_cookie_domain("i.chaoxing.com"), ".chaoxing.com")
        self.assertEqual(_cookie_domain("example.com"), ".example.com")


class TestPendingMedia(unittest.TestCase):
    """`_pending_media()` 必须把 work/exam 排除在外。

    这是 9.1「9 秒空转 3 轮还记成未完成」的根因：work 任务点混在 todo 里，
    循环体对它 `continue`，导致 todo 永不空、finished 永远 False。
    """

    def test_work_and_exam_excluded(self):
        from brushctl.engine.tasks import _pending_media
        atts = [
            {"module": "work", "fin": False, "idx": 0},
            {"module": "exam", "fin": False, "idx": 1},
            {"module": "video", "fin": False, "idx": 2},
        ]
        got = _pending_media(atts)
        self.assertEqual([a["idx"] for a in got], [2])

    def test_only_work_means_nothing_pending(self):
        from brushctl.engine.tasks import _pending_media
        self.assertEqual(_pending_media([{"module": "work", "fin": False, "idx": 0}]), [])

    def test_finished_items_excluded(self):
        from brushctl.engine.tasks import _pending_media
        atts = [{"module": "video", "fin": True, "idx": 0},
                {"module": "pdf", "fin": False, "idx": 1}]
        self.assertEqual([a["idx"] for a in _pending_media(atts)], [1])


class TestChapterPureHelpers(unittest.TestCase):
    def test_filter_prefix_ids_union_and_stable_order(self):
        from brushctl.engine.tasks import _filter_chapter_queue
        queue = [(1, {"txt": "  6.1 Intro", "chapter_id": "a"}),
                 (2, {"txt": "6.2 Next", "chapter_id": "b"}),
                 (3, {"txt": "7.1 Other", "chapter_id": "c"})]
        filtered, titles, ids = _filter_chapter_queue(
            queue, {"only_chapters": [" 6."], "only_chapter_ids": ["c"]})
        self.assertEqual([i for i, _ in filtered], [1, 2, 3])
        self.assertEqual(titles, ["6."])
        self.assertEqual(ids, {"c"})
        self.assertEqual(_filter_chapter_queue(queue, {})[0], queue)
        self.assertEqual(_filter_chapter_queue(queue, {"only_chapters": ["missing"]})[0], [])

    def test_plan_metrics(self):
        from brushctl.engine.tasks import _chapter_plan_metrics
        chapters = [{"skipped": "catalog_done"}, {"skipped": "content_done"}]
        queue = [(2, {"txt": "Second"})]
        metrics = _chapter_plan_metrics(chapters, [1], [2], queue, 3)
        self.assertEqual(metrics, {"total": 3, "catalog_done": 1, "content_confirmed": 1,
                                   "to_open": 1, "catalog_pending": 1, "catalog_unknown": 1,
                                   "first_to_open": "Second"})
        self.assertIsNone(_chapter_plan_metrics([], [], [], [], 0)["first_to_open"])

    def test_result_summary_excludes_unsupported_from_left_and_percent_denominator(self):
        from brushctl.engine.tasks import _chapter_result_summary
        chapters = [{"ok": True, "skipped": "catalog_done"},
                    {"ok": False, "unsupported": ["vote"]},
                    {"ok": False, "left": "未完成"}]
        summary = _chapter_result_summary(chapters, 1, 3)
        self.assertEqual((summary["skipped"], summary["unsupported"], summary["left"]), (1, 1, 1))
        self.assertEqual((summary["total_real"], summary["percent"]), (2, 50))
        empty = _chapter_result_summary([], 0, 0)
        self.assertEqual((empty["total_real"], empty["percent"]), (1, 0))


class TestUnsupportedOnly(unittest.TestCase):
    """`_unsupported_only()`：判断「剩下的全是脚本做不了的任务点」。

    1.1 高校实验室概述 1 的第二个任务点是 `zt/vote`（作品投票），`attach_frames()`
    把它归成 `other`。脚本对它只打一行「未知任务点类型」就跳过，于是 `marks.done`
    永远 False、每轮都重试，最后整门课被判 failed。这类节应该单独归类「需手动完成」，
    既不算我们没做完，也不能让整门课一直 failed。
    """

    def _atts(self, *mods, fin=()):
        return [{"module": m, "fin": m in fin, "idx": i, "src": f"x/{m}"}
                for i, m in enumerate(mods)]

    def test_only_other_is_unsupported(self):
        from brushctl.engine.tasks import _unsupported_only
        atts = self._atts("other")
        self.assertEqual([a["module"] for a in _unsupported_only(atts, do_test=True)],
                         ["other"])

    def test_video_left_means_not_unsupported(self):
        from brushctl.engine.tasks import _unsupported_only
        atts = self._atts("video", "other")
        self.assertEqual(_unsupported_only(atts, do_test=True), [])

    def test_work_left_with_test_enabled_is_not_unsupported(self):
        from brushctl.engine.tasks import _unsupported_only
        atts = self._atts("work", "other")
        self.assertEqual(_unsupported_only(atts, do_test=True), [])

    def test_work_left_with_test_disabled_is_unsupported(self):
        from brushctl.engine.tasks import _unsupported_only
        atts = self._atts("work")
        self.assertEqual([a["module"] for a in _unsupported_only(atts, do_test=False)],
                         ["work"])

    def test_all_finished_is_not_unsupported(self):
        from brushctl.engine.tasks import _unsupported_only
        self.assertEqual(_unsupported_only(self._atts("other", fin=("other",)), True), [])


class TestCdnFix(unittest.TestCase):
    """`cdnfix.needs_patch()`：只有坏边缘节点才换，别的域名一律不碰。

    这条修补是为了绕开 s2.cldisk.com 的 Range bug（总长自相矛盾 + 大跨度断流）。
    判错的代价很大：把 mooc1 的正常请求也改投 s1 会让整页打不开。
    """

    def test_bad_hosts_are_patched(self):
        from brushctl.farm import cdnfix
        for host in ("s2.cldisk.com", "s2.aichaoxing.com", "s3.cldisk.com"):
            url = f"https://{host}/sv-w3/video/aa/sd.mp4?at_=1&ak_=2"
            self.assertTrue(cdnfix.needs_patch(url), host)

    def test_good_and_unrelated_hosts_untouched(self):
        from brushctl.farm import cdnfix
        for url in ("https://s1.cldisk.com/a/sd.mp4",
                    "https://mooc1.chaoxing.com/ananas/modules/video/index.html",
                    "https://p2.cldisk.com/a/sd.mp4",
                    "https://s2.cldisk.com.evil.test/a/sd.mp4"):
            self.assertFalse(cdnfix.needs_patch(url), url)

    def test_rewrite_keeps_path_and_query(self):
        from brushctl.farm import cdnfix
        got = cdnfix._rewrite("https://s2.cldisk.com/sv-w3/v/sd.mp4?at_=1&ak_=2")
        self.assertEqual(got, "https://s1.cldisk.com/sv-w3/v/sd.mp4?at_=1&ak_=2")


class TestLoginReuse(unittest.TestCase):
    """同一档案不允许开第二个浏览器窗口。

    这是「登录页点得动却打不进字」的根因回归：Chromium 对同一
    `--user-data-dir` 走 ProcessSingleton，第二次 launch 会把 about:blank
    转发进已有实例并顶到前台，用户手里那张登录页退到后台，按键全落到空白页。
    `LoginManager.start()` 必须复用已有会话，而不是再 launch 一次。
    """

    class _Ctx:
        pages: list = []

        async def close(self):
            return None

    def setUp(self):
        from brushctl.api.login import LoginManager
        self.m = LoginManager()

    def tearDown(self):
        self.m.shutdown(timeout=5)

    def _sess(self, sid, label, status="waiting", ctx=True):
        from brushctl.api.login import Session
        return Session(sid=sid, platform="dx", label=label,
                       status=status, _ctx=self._Ctx() if ctx else None)

    def test_same_profile_reuses_live_session(self):
        s = self._sess("aaaa", "dx_2085")
        self.m.sessions["aaaa"] = s
        out = self.m.start("dx", "dx_2085")
        self.assertTrue(out["reused"])
        self.assertEqual(out["sid"], "aaaa")
        self.assertIn("已经开着", out["message"])
        # 不能再登记一条新会话（那意味着又发了一次 launch）
        self.assertEqual(list(self.m.sessions), ["aaaa"])

    def test_pending_session_is_reused_too(self):
        """窗口还在拉起中（ctx 尚未就绪）时连点第二次也要复用同一条会话。"""
        s = self._sess("bbbb", "dx_2085", status="starting", ctx=False)
        self.m.sessions["bbbb"] = s
        self.m._pending["dx-dx_2085"] = "bbbb"
        out = self.m.start("dx", "dx_2085")
        self.assertTrue(out["reused"])
        self.assertEqual(out["sid"], "bbbb")
        self.assertEqual(list(self.m.sessions), ["bbbb"])

    def test_different_label_not_reused(self):
        self.m.sessions["aaaa"] = self._sess("aaaa", "dx_2085")
        self.assertIsNone(self.m._reuse_live("dx", "dx_9999"))
        # 平台也参与档案名，换平台不算同一份档案
        self.assertIsNone(self.m._reuse_live("chaoxing", "dx_2085"))

    def test_dead_session_not_reused(self):
        self.m.sessions["cccc"] = self._sess("cccc", "dx_2085", status="error")
        self.assertIsNone(self.m._reuse_live("dx", "dx_2085"))

    def test_profile_name_sanitized(self):
        self.assertEqual(self.m._profile_name("dx", "dx 20/85"), "dx-dx_20_85")
        self.assertEqual(self.m._profile_name("dx", ""), "dx-acc")


if __name__ == "__main__":
    unittest.main(verbosity=2)
