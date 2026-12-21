"""号池：搜题酱账号的租借 / 冷却 / 日切。

不变量
  * 同一时刻一个账号最多被一个 lease 持有（inflight）。
  * lease 有 TTL：借出时记 monotonic 截止时间，acquire()/reap() 会把它收回来。
    进程崩溃重启后 _inflight 本来就是空的，所以「崩溃残留」不需要落盘。
  * 4002 = 当日额度用尽 -> 冷却到下一个 Asia/Shanghai 00:00，并记下
    quota_exhausted_at；它比 status 更硬：测活/重置把 status 改回 active，
    acquire() 仍会按这个时间戳把这个号跳过，直到第二天 00:00:05。
  * 3/303 = 登录态失效 -> dead，进告警队列，不再参与轮转。
  * 重新导入同一份 Cookie 不会把 dead 号复活（见 add()），也不会洗掉
    quota_exhausted_at。
  * **`energy` 不参与任何判断**：2026-11-30 实测三个号的 userinfo 都回
    energy=20，同时它们的 solve 全回 4002（当日实际已用 14/18/23 次）。
    它只是服务端自报的占位值，界面上标「参考」。
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

from ..config import get_config
from ..db import db, j, now, uj
from ..protocol.client import (ERRNO_NOT_LOGIN, ERRNO_QUOTA, ERRNO_RISK,
                               DxstClient, cookie_list_to_dict,
                               parse_cookie_header)

log = logging.getLogger(__name__)

# 风控冷却时长：不走 cfg.cooldown_minutes，因为它比普通失败的退避要长得多
_RISK_COOLDOWN = 30 * 60.0


class NoAvailableAccount(Exception):
    """号池暂时无可用号：任务应进入 blocked 而不是 failed。"""


@dataclass
class Lease:
    lease_id: str
    account_id: int
    label: str
    cookies: dict[str, str]
    expires_at: float          # wall clock，仅用于日志/展示
    expires_mono: float = 0.0  # monotonic，用于 TTL 判定
    _pool_token: str = ""     # fencing token，防止迟到 release 污染后续租约

    def client(self) -> DxstClient:
        return DxstClient(cookies=self.cookies)


def _today() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d")


def _next_midnight() -> float:
    tz = dt.timezone(dt.timedelta(hours=8))
    d = dt.datetime.now(tz)
    nxt = (d + dt.timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
    return nxt.timestamp()


def _day_start() -> float:
    """本额度日的起点（Asia/Shanghai 00:00:05），用于判断 quota_exhausted_at 还作不作数。"""
    tz = dt.timezone(dt.timedelta(hours=8))
    d = dt.datetime.now(tz)
    return d.replace(hour=0, minute=0, second=5, microsecond=0).timestamp()


def _cookie_pairs(cookies: Any) -> list[dict[str, str]]:
    """把各种形态的 cookie 归一成 [{"name","value"}]，并按 name 排序，方便比较。"""
    out: list[dict[str, str]] = []
    for c in uj(cookies, []) or []:
        if isinstance(c, dict) and c.get("name"):
            out.append({"name": str(c["name"]), "value": str(c.get("value", ""))})
    out.sort(key=lambda x: x["name"])
    return out


class AccountPool:
    def __init__(self) -> None:
        self.cfg = get_config().pool
        # account_id -> (lease_id, monotonic 截止时间)
        self._inflight: dict[int, tuple[str, float]] = {}
        self._pool_token = uuid.uuid4().hex
        self._lock = threading.Lock()

    # ---------- 增删改查 ----------

    def add(self, label: str, cookies: list[dict] | str, uid: str | None = None,
            vip: bool = False) -> int:
        if isinstance(cookies, str):
            cookies = [{"name": k, "value": v}
                       for k, v in parse_cookie_header(cookies).items()]
        pairs = _cookie_pairs(cookies)
        row = db().one("SELECT id, cookies, status FROM dx_account WHERE label=?", (label,))
        if row and _cookie_pairs(row["cookies"]) == pairs:
            # 同一份 Cookie 重复导入：只刷新 uid/vip，不动状态。
            # 否则批量导入会把已经判死的号全部「诈尸」，下一个任务立刻再撞 3/303。
            db().exec(
                "UPDATE dx_account SET uid=COALESCE(?, uid), vip=MAX(?, vip) WHERE id=?",
                (uid, int(vip), int(row["id"])))
            return int(row["id"])

        cur = db().exec(
            "INSERT INTO dx_account(label,cookies,uid,vip,created_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(label) DO UPDATE SET "
            "cookies=excluded.cookies, "
            "uid=COALESCE(excluded.uid, dx_account.uid), "
            "vip=MAX(excluded.vip, dx_account.vip), "
            # 换了新 Cookie 才认为登录态被修好了；但「今天额度已打光」这件事
            # 是新 Cookie 也改不了的事实，所以 quota_exhausted_at 不在这里清 ——
            # 否则用户重新粘一次同样的号，就能把 4002 洗掉、白撞一整天。
            "status='active', cooldown_until=0, daily_used=0, fail_count=0",
            (label, j(pairs), uid, int(vip), now()),
        )
        if cur.lastrowid:
            return int(cur.lastrowid)
        row = db().one("SELECT id FROM dx_account WHERE label=?", (label,))
        return int(row["id"]) if row else 0

    def list(self, include_cookies: bool = False) -> list[dict[str, Any]]:
        """默认**不返回 Cookie 值** —— 这个结构会直接进 /api/pool 的响应体。
        需要的内部调用方显式传 include_cookies=True。"""
        day_start = _day_start()
        today = _today()
        out = []
        for r in db().rows("SELECT * FROM dx_account ORDER BY id"):
            d = dict(r)
            if d['daily_date'] != today:
                d['daily_used'] = 0
            pairs = _cookie_pairs(d.get("cookies"))
            # quota_spent_today 才是「今天还能不能借出去」的真相；
            # energy 只是服务端自报的占位值，前端标成参考。
            d["quota_spent_today"] = float(d.get("quota_exhausted_at") or 0) >= day_start
            if include_cookies:
                d["cookies"] = pairs
            else:
                d.pop("cookies", None)
                d["cookie_count"] = len(pairs)
                d["cookie_names"] = [p["name"] for p in pairs]
            out.append(d)
        return out

    def get(self, account_id: int) -> dict[str, Any] | None:
        row = db().one("SELECT * FROM dx_account WHERE id=?", (int(account_id),))
        if not row:
            return None
        d = dict(row)
        d["cookies"] = _cookie_pairs(d.get("cookies"))
        return d

    def set_status(self, account_id: int, status: str, cooldown_until: float = 0) -> None:
        db().exec("UPDATE dx_account SET status=?, cooldown_until=? WHERE id=?",
                  (status, cooldown_until, account_id))

    def quota_spent(self, account_id: int) -> bool:
        """True = 本额度日内服务端已经说过「今日额度打光」（errNo=4002）。

        `userinfo` 回的 `energy` 不能用来判这个：2026-11-30 实测三个号
        `energy` 全是 20，而它们的 `solve` 全是 4002，当日实际已用 14/18/23 次。
        `daily_used` 也不准（只数我们自己发的请求，用户在插件里手搜的不算）。
        只有服务端亲口回的 4002 是权威信号，所以单独记一个时间戳。
        过了下一个 00:00:05 自动失效。
        """
        row = db().one("SELECT quota_exhausted_at FROM dx_account WHERE id=?",
                       (int(account_id),))
        if not row:
            return False
        ts = float(row["quota_exhausted_at"] or 0)
        return ts > 0 and ts >= _day_start()

    def mark_quota_exhausted(self, account_id: int) -> None:
        """记下「今天打光了」并冷却到次日。测活/重置都不能把这条抹掉。"""
        db().exec(
            "UPDATE dx_account SET quota_exhausted_at=?, status='cooling',"
            " cooldown_until=? WHERE id=?",
            (now(), _next_midnight(), int(account_id)))

    def delete(self, account_id: int) -> None:
        db().exec("DELETE FROM dx_account WHERE id=?", (account_id,))

    # ---------- 租借 ----------

    def acquire(self, exclude: set[int] | None = None) -> Lease:
        exclude = exclude or set()
        today = _today()
        day_start = _day_start()
        sql = ("SELECT * FROM dx_account WHERE status='active' AND cooldown_until<=? "
               "ORDER BY CASE WHEN daily_date=? THEN daily_used ELSE 0 END, last_used_at ASC LIMIT 1000")
        # 只读查询放在锁外：sqlite 的读也可能因为别的线程持写锁而等 busy_timeout，
        # 那一等是在事件循环里（调用方多数是 async），不能把 self._lock 一起搭进去。
        # 也不能「先 LIMIT 50 再在 Python 里筛」：池子超过 50 个号之后，第 51 个
        # 之后的号永远借不到（筛完直接判枯竭）。行数本来只有几十条，全取回来没成本。
        rows = list(db().rows(sql, (now(), today)))
        with self._lock:
            # 先把过期的 lease 收回来，否则漏 release 的号会永久不可借
            self._reap_locked()
            for r in rows:
                if r["id"] in exclude or r["id"] in self._inflight:
                    continue
                # 今日已被服务端明确判过 4002 的号不再借：即使它被「测活」或「重置」
                # 误置回 active，也拦在这里。过了 00:00:05 这个时间戳自动失效。
                if float(r["quota_exhausted_at"] or 0) >= day_start:
                    continue
                lease_id = uuid.uuid4().hex[:12]
                ttl = float(self.cfg.lease_ttl_seconds or 90)
                self._inflight[r["id"]] = (lease_id, time.monotonic() + ttl)
                db().exec("UPDATE dx_account SET last_used_at=? WHERE id=?", (now(), r["id"]))
                return Lease(
                    lease_id=lease_id,
                    account_id=int(r["id"]),
                    label=str(r["label"]),
                    cookies=cookie_list_to_dict(uj(r["cookies"], [])),
                    expires_at=now() + ttl,
                    expires_mono=time.monotonic() + ttl,
                    _pool_token=self._pool_token,
                )
        raise NoAvailableAccount(
            "号池无可用账号（全部 cooling/dead、今日额度已用尽，或都在 inflight）")

    def release(self, lease: Lease, errno: int | None = 0, note: str = "") -> None:
        """归还。幂等：同一个 lease 重复 release 只有第一次生效。

        **租约过期也照样记账**：以前 `cur[1] <= monotonic()` 时 pop 完直接 return，
        于是「上游已经花掉一次额度、只是我们这边 TTL 先到了」的情况下
        `daily_used` 不加、`quota_exhausted_at` 不写、dead 不标 —— 号池会以为
        这个号还很干净，下一轮继续借出去白撞一次。租约过期只说明**所有权**丢了，
        不说明上游那句话没发生过。
        """
        with self._lock:
            # Pool instance + current inflight lease must both match; absent entries mean
            # the lease expired/reaped or was already released, so late results are stale.
            cur = self._inflight.get(lease.account_id)
            if lease._pool_token != self._pool_token or cur is None or cur[0] != lease.lease_id:
                return
            expired = cur[1] <= time.monotonic()
            self._inflight.pop(lease.account_id, None)
        aid = lease.account_id
        # None is a neutral return (e.g. task cancellation): free ownership only.
        if errno is None:
            return
        if expired:
            log.warning("号池: 账号 #%s 的租约 %s 已过期才归还，仍按 errno=%s 记账",
                        aid, lease.lease_id, errno)

        # 按返回日原子记账，避免跨午夜的请求累加到昨天或覆盖新一天的计数。
        counted = ("UPDATE dx_account SET daily_used=CASE WHEN daily_date=? THEN daily_used+1 "
                   "ELSE 1 END, daily_date=?, ")
        today = _today()
        if errno == 0:
            db().exec(
                counted + "ok_count=ok_count+1, fail_count=0, last_used_at=? WHERE id=?",
                (today, today, now(), aid))
            return

        if errno == ERRNO_QUOTA:
            if self.cfg.on_quota_exhausted == "daily_reset":
                # quota_exhausted_at 是「服务端亲口说打光」的唯一证据：acquire() 会拿它
                # 硬拦，测活/重置都洗不掉，只有过了下一个 00:00:05 才作废。
                db().exec(counted + "status='cooling', cooldown_until=?, quota_exhausted_at=? WHERE id=?",
                          (today, today, _next_midnight(), now(), aid))
            else:
                # "cooldown" 模式：只按 cooldown_minutes 冷却，**不写**
                # quota_exhausted_at。以前这里无条件写，acquire() 又拿它硬拦到
                # 次日 00:00:05，于是这个配置项等于没有 —— 选了 cooldown 也白等一天。
                db().exec(counted + "status='cooling', cooldown_until=? WHERE id=?",
                          (today, today, now() + float(self.cfg.cooldown_minutes) * 60, aid))
            return

        if errno in ERRNO_NOT_LOGIN:
            db().exec("UPDATE dx_account SET status='dead', last_used_at=? WHERE id=?",
                      (now(), aid))
            return

        if errno == ERRNO_RISK:
            db().exec("UPDATE dx_account SET status='cooling', cooldown_until=? WHERE id=?",
                      (now() + _RISK_COOLDOWN, aid))
            return

        # 其它错误（含网络异常传进来的 -1）：计数，连续 3 次冷却。
        # 一条事务里读完再写，别让两个线程交错把 fail_count 抹掉。
        with db().tx() as c:
            row = c.execute("SELECT fail_count FROM dx_account WHERE id=?", (aid,)).fetchone()
            if row is None:
                return
            n = int(row[0] or 0) + 1
            if n >= 3:
                c.execute("UPDATE dx_account SET fail_count=0, status='cooling',"
                          " cooldown_until=? WHERE id=?",
                          (now() + self.cfg.cooldown_minutes * 60, aid))
            else:
                c.execute("UPDATE dx_account SET fail_count=? WHERE id=?", (n, aid))

    def _reap_locked(self) -> int:
        t = time.monotonic()
        dead = [aid for aid, (_lid, exp) in self._inflight.items() if exp <= t]
        for aid in dead:
            self._inflight.pop(aid, None)
        return len(dead)

    def reap(self) -> int:
        """回收超时 lease。返回回收数量。

        由 Scheduler 每轮 poll 调用一次；即使没人调，acquire() 里也会兜一层，
        所以漏 release 的号最多卡一个 TTL 就会自己回到池子里。

        这里**不改库**：lease 过期不代表账号有问题，状态由 release 时的 errno 决定。
        """
        with self._lock:
            return self._reap_locked()

    async def acquire_async(self, exclude: set[int] | None = None) -> Lease:
        """给 async 调用方用：sqlite 读写挪到线程池，别把事件循环按在 busy_timeout 上。"""
        return await asyncio.to_thread(self.acquire, exclude)

    async def release_async(self, lease: Lease, errno: int | None = 0, note: str = "") -> None:
        """给 async 调用方用（见 `acquire_async`）。"""
        await asyncio.to_thread(self.release, lease, errno, note)

    def stats(self) -> dict[str, Any]:
        rows = db().rows(
            "SELECT status, COUNT(*) n FROM dx_account GROUP BY status")
        today = _today()
        used_today = db().one(
            "SELECT COALESCE(SUM(daily_used),0) s FROM dx_account WHERE daily_date=?", (today,))
        by = {r["status"]: int(r["n"]) for r in rows}
        with self._lock:
            self._reap_locked()
            inflight = len(self._inflight)
        # 今日已被服务端判过 4002 的号：它们虽然可能还挂着 active（被测活误置），
        # 但实际借不出来，统计时要单独说清楚，否则界面显示「3 个可用」却一搜就报错。
        # 池枯竭 = 一个**借得出来**的 active 号都没有。以前只算 active==0，
        # 于是「3 个 active 但今天全部 4002」时 exhausted=False，
        # 界面上那句「章节测验已暂停，视频继续」的提示就不会出现。
        spent = db().one(
            "SELECT COUNT(*) n FROM dx_account WHERE quota_exhausted_at>=?", (_day_start(),))
        spent_n = int(spent["n"]) if spent else 0
        usable = max(0, by.get("active", 0) - spent_n)
        # 冷却中最早结束的那个时间点：界面用它显示「明早 00:00 恢复」。
        cd = db().one(
            "SELECT COALESCE(MIN(NULLIF(cooldown_until,0)),0) t FROM dx_account"
            " WHERE status='cooling'")
        return {
            "by_status": by,
            "total": sum(by.values()),
            "active": by.get("active", 0),
            "usable": usable,
            "quota_spent_today": spent_n,
            "used_today": int(used_today["s"]) if used_today else 0,
            "inflight": inflight,
            "exhausted": usable == 0 and inflight == 0 and bool(by),
            "resume_at": float(cd["t"]) if cd else 0.0,
        }

    async def stats_async(self) -> dict[str, Any]:
        """给 async 调用方用（见 `acquire_async`）。"""
        return await asyncio.to_thread(self.stats)


pool = AccountPool()
