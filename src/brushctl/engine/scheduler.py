"""单进程调度器。空闲槽位决定领取上限，运行任务通过心跳续租。"""
from __future__ import annotations

import asyncio
import socket
import traceback
import uuid
from typing import Any

from ..config import get_config
from ..db import db, j, now, prune_events, uj
from ..farm.browser import SlotPool
from ..pool.quota import NoAvailableAccount, pool as account_pool
from .tasks import REGISTRY, KickedOut, TaskCtx

# 事件清理节奏：每 5 分钟一次（主循环 2 秒一轮，所以数轮数）
PRUNE_EVERY_TICKS = 150


class Scheduler:
    # 被学习通判「账号在别处登录」时，任务该让出去多久。
    # 不能像普通失败那样 30 秒就回来 —— 另一端还在刷，回来只会接着互踢。
    kick_backoff = 20 * 60.0

    def __init__(self) -> None:
        self.cfg = get_config().scheduler
        self.owner = f"{socket.gethostname()}:{uuid.uuid4().hex[:6]}"
        self.slots = SlotPool()
        self._stop = asyncio.Event()
        self._ticks = 0
        self._running: set[asyncio.Task] = set()
        self._by_task: dict[int, asyncio.Task] = {}   # task_id -> 正在跑的那个 asyncio 任务

    # ---------- 主循环 ----------

    async def start(self) -> None:
        self._stop.clear()
        try:
            await self.slots.start_all()
            await asyncio.to_thread(self._log, None, f"scheduler {self.owner} 启动，槽位 {self.slots.n}")
            while not self._stop.is_set():
                try:
                    expired_local = await asyncio.to_thread(self.reap)
                    for tid in expired_local:
                        self.cancel_local(tid)
                    await asyncio.to_thread(account_pool.reap)
                    self._ticks += 1
                    if self._ticks % PRUNE_EVERY_TICKS == 0:
                        n = await asyncio.to_thread(prune_events)
                        if n:
                            await asyncio.to_thread(self._log, None, f"清理 {n} 条过期事件")
                    if not self._stop.is_set():
                        await self._dispatch_due()
                except Exception:  # noqa: BLE001
                    await asyncio.to_thread(self._log, None,
                                            "调度循环异常:\n" + traceback.format_exc(), "error")
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.cfg.poll_interval)
                except TimeoutError:
                    pass
        finally:
            runners = tuple(self._running)
            for runner in runners:
                if not runner.cancelling():
                    runner.cancel()
            await asyncio.gather(*runners, return_exceptions=True)
            try:
                await asyncio.to_thread(self._release_owned_tasks)
            finally:
                await self.slots.stop_all()

    def stop(self) -> None:
        self._stop.set()

    def cancel_local(self, task_id: int) -> bool:
        """在调度器所属事件循环中取消任务。"""
        t = self._by_task.get(task_id)
        return bool(t and t.cancelling() == 0 and t.cancel())

    async def _dispatch_due(self) -> None:
        capacity = self.slots.n - len(self._running)
        if capacity <= 0:
            return
        due = await asyncio.to_thread(self._claim_due, capacity, tuple(self._by_task))
        for row in due:
            tid = int(row["id"])
            task = asyncio.create_task(self._run_one(dict(row)))
            self._running.add(task)
            self._by_task[tid] = task
            task.add_done_callback(lambda fut, tid=tid: self._forget(tid, fut))

    def _forget(self, tid: int, task: asyncio.Task) -> None:
        self._running.discard(task)
        if self._by_task.get(tid) is task:
            self._by_task.pop(tid)
        if not task.cancelled() and (exc := task.exception()) is not None:
            asyncio.get_running_loop().call_exception_handler({
                "message": f"调度任务 {tid} 异常退出", "exception": exc,
            })

    # ---------- 取任务 ----------

    def _claim_due(self, capacity: int, local_ids: tuple[int, ...] = ()) -> list[Any]:
        """在同一事务内筛选可运行任务并领取，最多填满空闲槽位。"""
        if capacity <= 0:
            return []
        occupied = "r.state='running'"
        if local_ids:
            marks = ','.join('?' for _ in local_ids)
            occupied = f"({occupied} OR r.id IN ({marks}))"
        sql = f"""WITH busy AS (
                     SELECT r.learner_id, l.platform FROM task r
                     JOIN learner l ON l.id=r.learner_id WHERE {occupied}
                   )
                   SELECT t.id FROM task t JOIN learner l ON l.id=t.learner_id
                   WHERE t.state='queued' AND t.next_run_at<=?
                     AND NOT EXISTS (SELECT 1 FROM busy b WHERE b.learner_id=t.learner_id)
                     AND (NOT ? OR l.platform='' OR NOT EXISTS (
                         SELECT 1 FROM busy b WHERE b.platform=l.platform))
                     AND NOT EXISTS (
                         SELECT 1 FROM task p WHERE p.learner_id=t.learner_id
                           AND p.id<>t.id AND p.updated_at > ?
                           AND p.state IN ('done','failed','blocked','cancelled'))
                   ORDER BY t.priority, t.queue_pos, t.next_run_at, t.id LIMIT 1"""
        ts = now()
        # `learner_gap_seconds`：同一 learner 上一个任务刚落幕时先歇一会儿再开下一个。
        # 以前这个配置项读进来了但**从来没用过**（死配置），连排几门课时会一个接一个
        # 立刻开局，平台侧看到的是同一台设备在秒级内连续切换课程。填 0 可关掉。
        gap = float(self.cfg.learner_gap_seconds or 0)
        gap_before = ts - max(0.0, gap)
        out = []
        with db().tx() as c:
            for _ in range(capacity):
                candidate = c.execute(sql, (*local_ids, ts, self.cfg.platform_exclusive,
                                            gap_before)).fetchone()
                if candidate is None:
                    break
                tid = candidate["id"]
                c.execute("""UPDATE task SET state='running',
                             progress='{}', lease_owner=?, lease_until=?, updated_at=? WHERE id=?""",
                          (self.owner, ts + self.cfg.task_lease_seconds, ts, tid))
                out.append(c.execute("SELECT * FROM task WHERE id=?", (tid,)).fetchone())
        return out

    # ---------- 租约心跳 ----------

    def _begin_attempt(self, task_id: int) -> bool:
        """Count an attempt only after owning a browser slot and before handler work."""
        cur = db().exec(
            "UPDATE task SET attempts=attempts+1, updated_at=? "
            "WHERE id=? AND state='running' AND lease_owner=?",
            (now(), task_id, self.owner))
        return bool(cur.rowcount)

    def _abandon_attempt(self, task_id: int) -> None:
        """取消路径：把 `_begin_attempt` 刚加的那一次退回去。

        用户点「取消」、心跳发现租约丢失、停服务，这几种都和被取消任务的
        `attempts` 无关。不退的话，同一个任务反复取消/重试几次就攒到
        `max_attempts`，之后第一次真实失败会被直接判 failed。
        """
        db().exec(
            "UPDATE task SET attempts=MAX(0, attempts-1), updated_at=? "
            "WHERE id=? AND attempts>0", (now(), task_id))

    def _renew_lease(self, task_id: int) -> bool:
        """续租。返回 False 表示任务已经不归自己了（被 reap 收走 / 被取消）。

        续租带 `lease_owner=self.owner` 前置条件，所以「已经被别人 claim 走」
        的任务不会被我们偷偷抢回来。
        """
        cur = db().exec(
            """UPDATE task SET lease_until=?, updated_at=?
               WHERE id=? AND state='running' AND lease_owner=? AND lease_until>?""",
            (now() + self.cfg.task_lease_seconds, now(), task_id, self.owner, now()))
        return bool(cur.rowcount)

    async def _heartbeat(self, task_id: int, runner: asyncio.Task) -> None:
        interval = max(0.1, float(self.cfg.task_lease_seconds) / 3.0)
        while True:
            await asyncio.sleep(interval)
            try:
                ok = await asyncio.to_thread(self._renew_lease, task_id)
            except Exception:  # noqa: BLE001
                # 无法确认租约仍归自己时，宁可停任务，也不能继续产生副作用。
                if not runner.done() and not runner.cancelling():
                    runner.cancel()
                return
            if not ok:
                if not runner.done() and not runner.cancelling():
                    runner.cancel()
                return

    # ---------- 执行 ----------

    async def _run_one(self, task: dict[str, Any]) -> None:
        task_id = int(task["id"])
        if not await asyncio.to_thread(self._renew_lease, task_id):
            return
        learner = await asyncio.to_thread(
            db().one, "SELECT * FROM learner WHERE id=?", (task["learner_id"],))
        kind = task["kind"]
        fn = REGISTRY.get(kind)
        if not learner or fn is None:
            error = "learner 不存在" if not learner else f"未注册的任务类型 {kind}"
            await asyncio.to_thread(self._finish, task_id, "failed", error)
            return

        runner = asyncio.current_task()
        assert runner is not None
        # 领取后立即续租；等待浏览器槽位也属于任务生命周期，避免长时间排队
        # 时 lease 过期并被另一调度器重新领取。
        hb = asyncio.create_task(self._heartbeat(task_id, runner))
        slot = None
        ctx = None
        try:
            slot = await self.slots.acquire()
            # 槽位等待期间若租约丢失，heartbeat 会取消 runner；此处再做一道
            # 同步所有权检查，确保 handler 开始前仍持有任务。
            if not await asyncio.to_thread(self._renew_lease, task_id):
                return
            ctx = TaskCtx(task_id=task_id, kind=kind, payload=uj(task["payload"], {}),
                          learner=dict(learner), slot=slot, pool=account_pool, live=True,
                          lease_owner=self.owner)
            if not await asyncio.to_thread(self._begin_attempt, task_id):
                return
            task["attempts"] = int(task.get("attempts", 0)) + 1
            try:
                await self._execute(task, ctx, fn)
            except asyncio.CancelledError:
                # 被取消（用户点「取消」/ 心跳判定租约丢失 / 停服务）不是一次
                # 业务失败，不能计进 attempts。以前这里不留痕：取消一次就 +1，
                # 反复启停几次就把 max_attempts 攒满，下一次真正的失败直接判
                # failed，日志里还写着「第 4 次」。
                await asyncio.to_thread(self._abandon_attempt, task_id)
                raise
        finally:
            hb.cancel()
            try:
                if slot is not None:
                    await self.slots.release_clean(slot)
            finally:
                await asyncio.gather(hb, return_exceptions=True)
            if ctx is not None:
                await ctx.flush_db()

    async def _execute(self, task: dict[str, Any], ctx: TaskCtx, fn) -> None:
        tid = ctx.task_id
        try:
            await ctx.slot.start()
            result = await fn(ctx)
        except NoAvailableAccount as exc:
            # 号池枯竭不是「这个任务跑挂了」：额度明天会回来。blocked 必须
            # **不烧 attempts**，否则今天池子空三次，任务就被判 failed，
            # 明天额度回来了也不会再自动重试（文档 §5 一直是这么写的，
            # 但 `_begin_attempt` 在 handler 之前就 +1 了，实现没跟上）。
            await asyncio.to_thread(self._abandon_attempt, tid)
            if hasattr(ctx, "flush_db"):
                await ctx.flush_db()
            await asyncio.to_thread(self._finish, tid, "blocked", f"号池枯竭: {exc}", None, ctx.events)
        except KickedOut as exc:
            # 账号在别处登录被反复踢回首页。这不是「我们跑挂了」，重试节奏照搬
            # 30/60/120 秒只会和另一端继续互踢，所以单独走一条长退避。
            msg = str(exc) or "账号在别处登录，被反复踢下线"
            ctx.log(msg, level="warn", code="kicked_out")
            # 被另一端踢下去同样不是我们的失败：让出去等 20 分钟再来，
            # 不该吃掉 max_attempts 的名额。
            await asyncio.to_thread(self._abandon_attempt, tid)
            if hasattr(ctx, "flush_db"):
                await ctx.flush_db()
            await asyncio.to_thread(self._retry, ctx, int(task["attempts"]), msg,
                                    self.kick_backoff)
        except Exception as exc:  # noqa: BLE001
            attempts = int(task["attempts"])
            msg = f"{type(exc).__name__}: {exc}"
            ctx.log(msg, level="error", data=traceback.format_exc()[-1500:])
            if hasattr(ctx, "flush_db"):
                await ctx.flush_db()
            if attempts >= self.cfg.max_attempts:
                await asyncio.to_thread(self._finish, tid, "failed", msg, None, ctx.events)
            else:
                await asyncio.to_thread(self._retry, ctx, attempts, msg)
        else:
            left = int(result.get("left", 0) or 0) if ctx.kind == "brush" and isinstance(result, dict) else 0
            # 「剩几节没做完」里要剔掉脚本根本做不了的那部分（zt/vote 投票之类），
            # 否则一门课只要有这种任务点就永远 failed、永远重刷 30 分钟。
            stuck = int(result.get("unsupported", 0) or 0) if isinstance(result, dict) else 0
            # 脚本跑完整门课就视为已完成；有没刷完/做不了的章节只在结果里注明，
            # 不再整条任务失败、反复重刷（用户可在面板上看到「失败/跳过 X 章」）。
            state = "done"
            skipped_n = left + stuck
            error = f"已完成（失败/跳过 {skipped_n} 章）" if skipped_n else None
            if hasattr(ctx, "flush_db"):
                await ctx.flush_db()
            await asyncio.to_thread(self._finish, tid, state, error, result, ctx.events)

    def _retry(self, ctx: TaskCtx, attempts: int, msg: str,
               backoff: float | None = None) -> None:
        if backoff is None:
            backoff = min(600, 30 * (2 ** attempts))
        ts = now()
        cur = db().exec(
            """UPDATE task SET state='queued', last_error=?, next_run_at=?,
               lease_owner=NULL, lease_until=0, updated_at=?
               WHERE id=? AND state='running' AND lease_owner=?""",
            (msg, ts + backoff, ts, ctx.task_id, self.owner))
        if cur.rowcount:
            self._dump_events(ctx.task_id, ctx.slot.index, ctx.events)
            mins = f"{backoff / 60:.0f} 分钟" if backoff >= 60 else f"{backoff:.0f}s"
            self._log(ctx.task_id, f"失败，{mins}后重试（第 {attempts} 次）: {msg}", level="warn")

    def _finish(self, task_id: int, state: str, err: str | None,
                result: Any = None, events: list[dict] | None = None) -> None:
        """只结束仍属于本调度器的运行任务。"""
        cur = db().exec(
            """UPDATE task SET state=?, last_error=?, progress=?, lease_owner=NULL,
               lease_until=0, updated_at=?
               WHERE id=? AND state='running' AND lease_owner=?""",
            (state, err, j({"result": result, "finished_at": now()}), now(), task_id,
             self.owner))
        if not cur.rowcount:
            row = db().one("SELECT state FROM task WHERE id=?", (task_id,))
            cur_state = (row["state"] if row else "?")
            if cur_state == state:
                return      # 已经是这个状态了（取消路径的重复调用），静默
            self._log(task_id, f"状态未写入：任务当前是 {cur_state}，本进程想写 {state}",
                      level="warn")
            return
        self._dump_events(task_id, None, events or [])
        self._log(task_id, f"-> {state}" + (f": {err}" if err else ""))

    # ---------- 事件 ----------

    def _dump_events(self, task_id: int, slot: int | None, events: list[dict]) -> None:
        if not events:
            return
        c = db().conn()
        c.executemany(
            "INSERT INTO task_event(task_id,slot,level,code,message,data,ts)"
            " VALUES(?,?,?,?,?,?,?)",
            [(task_id, slot, e.get("level", "info"), e.get("code"),
              e.get("message", ""), j(e.get("data")) if e.get("data") else None,
              e.get("ts", now())) for e in events])

    def _log(self, task_id: int | None, message: str, level: str = "info") -> None:
        db().exec("INSERT INTO task_event(task_id,level,message,ts) VALUES(?,?,?,?)",
                  (task_id, level, message, now()))
        # flush=True：`pythonw.exe` 起的进程 stdout 是块缓冲（4/8 KB），
        # 崩溃或 `taskkill` 时缓冲区里最后几行会整段丢掉 —— 而那几行恰好是
        # 「为什么崩的」。调度日志量很小，逐行 flush 的代价可以忽略。
        print(f"[sched] {message}", flush=True)

    # ---------- 看门狗 ----------

    def reap(self) -> list[int]:
        """回收过期租约并返回本进程持有的任务，供事件循环取消本地 runner。"""
        ts = now()
        with db().tx() as c:
            local = [int(row[0]) for row in c.execute(
                "SELECT id FROM task WHERE state='running' AND lease_owner=? AND lease_until<=?",
                (self.owner, ts)).fetchall()]
            n = c.execute(
                "UPDATE task SET state='queued', lease_owner=NULL, lease_until=0, updated_at=?"
                " WHERE state='running' AND lease_until<=?", (ts, ts)).rowcount
        if n:
            self._log(None, f"回收 {n} 个过期租约任务", level="warn")
        return local

    def _release_owned_tasks(self) -> None:
        """正常退出时归还本调度器尚未结束的任务。"""
        db().exec(
            """UPDATE task SET state='queued', lease_owner=NULL, lease_until=0, updated_at=?
               WHERE state='running' AND lease_owner=?""", (now(), self.owner))


scheduler = Scheduler()
