"""SQLite 存储层。

四张表：
  dx_account  搜题酱账号（额度池，全局共享）
  learner     网课平台账号（1 个 learner 绑 1 个浏览器槽位跑）
  task        任务队列（含租约、重试、状态机）
  task_event  任务事件流（可观测性，也是面板的数据源）
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

from .config import get_config

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS dx_account (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    label         TEXT UNIQUE NOT NULL,
    cookies       TEXT NOT NULL DEFAULT '[]',   -- JSON [{"name":"DXUSS","value":"..."}]
    uid           TEXT,
    vip           INTEGER NOT NULL DEFAULT 0,
    energy        INTEGER,
    status        TEXT NOT NULL DEFAULT 'active',  -- active|cooling|dead
    cooldown_until REAL NOT NULL DEFAULT 0,
    daily_used    INTEGER NOT NULL DEFAULT 0,
    daily_date    TEXT,
    ok_count      INTEGER NOT NULL DEFAULT 0,
    fail_count    INTEGER NOT NULL DEFAULT 0,
    last_used_at  REAL NOT NULL DEFAULT 0,
    created_at    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS learner (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    label         TEXT UNIQUE NOT NULL,
    platform      TEXT NOT NULL,               -- chaoxing|zhihuishu|welearn|ouchn|...
    account       TEXT,                        -- 平台用户名（仅记录）
    cookies       TEXT NOT NULL DEFAULT '[]',  -- 平台登录态
    extra         TEXT NOT NULL DEFAULT '{}',  -- 学校/课程 id 等
    status        TEXT NOT NULL DEFAULT 'active',
    created_at    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS task (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    learner_id    INTEGER NOT NULL,
    kind          TEXT NOT NULL,               -- brush|homework|exam（对外只有这三种）
    payload       TEXT NOT NULL DEFAULT '{}',
    state         TEXT NOT NULL DEFAULT 'queued',
    attempts      INTEGER NOT NULL DEFAULT 0,
    priority      INTEGER NOT NULL DEFAULT 100,
    next_run_at   REAL NOT NULL DEFAULT 0,
    lease_owner   TEXT,
    lease_until   REAL NOT NULL DEFAULT 0,
    last_error    TEXT,
    progress      TEXT NOT NULL DEFAULT '{}',
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    FOREIGN KEY (learner_id) REFERENCES learner(id)
);

CREATE INDEX IF NOT EXISTS idx_task_due ON task(state, next_run_at);
CREATE INDEX IF NOT EXISTS idx_task_learner ON task(learner_id, state);
-- 调度器每 2 秒要跑一次「回收过期租约」（`reap()`：state+lease_until）和
-- 「归还在跑的任务」（state+lease_owner）。没有这两个索引就是每 2 秒全表扫一遍。
CREATE INDEX IF NOT EXISTS idx_task_lease ON task(state, lease_until);
CREATE INDEX IF NOT EXISTS idx_task_owner ON task(state, lease_owner);

CREATE TABLE IF NOT EXISTS task_event (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    INTEGER,
    slot       INTEGER,
    level      TEXT NOT NULL DEFAULT 'info',
    code       TEXT,
    message    TEXT,
    data       TEXT,
    ts         REAL NOT NULL
);

-- 事件表是全项目唯一的高频写入表（每条进度都插一行）。没有索引时
-- `WHERE task_id=? ORDER BY id DESC` 和 `WHERE ts>?` 全是全表扫描，
-- 面板每 3 秒刷一次，表涨到十万行后每次都卡几百毫秒。
CREATE INDEX IF NOT EXISTS idx_event_task ON task_event(task_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_event_ts ON task_event(ts);

-- 学习者登录后自动扫描出来的课程（一门课一行，per learner）
CREATE TABLE IF NOT EXISTS course (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    learner_id    INTEGER NOT NULL,
    platform      TEXT NOT NULL,
    ext_id        TEXT NOT NULL,               -- 平台侧 courseId
    clazzid       TEXT,
    cpi           TEXT,
    name          TEXT NOT NULL DEFAULT '',
    teacher       TEXT,
    url           TEXT,
    chapter_count INTEGER NOT NULL DEFAULT 0,  -- 0 = 还没深扫
    work_count    INTEGER NOT NULL DEFAULT -1, -- -1 = 还没深扫
    exam_count    INTEGER NOT NULL DEFAULT -1,
    done_chapters INTEGER NOT NULL DEFAULT 0,
    closed        INTEGER NOT NULL DEFAULT 0,  -- 1 = 已结课（平台侧「课程已结束」）
    -- 学习通自带的「任务点进度: 23/71 32%」（mooc2-ans 课程页上就有，扫描时顺手抓）
    job_done      INTEGER NOT NULL DEFAULT 0,
    job_total     INTEGER NOT NULL DEFAULT 0,
    job_percent   INTEGER NOT NULL DEFAULT 0,
    -- 是否**真的读到过**平台的「已完成任务点: X/Y」。
    -- 0 = 还没扫到（界面显示 `-`）；1 = 读到了，此时 job_total=0 意味着
    -- 这门课平台侧就没有任务点（界面显示「无任务点」）。
    job_scanned   INTEGER NOT NULL DEFAULT 0,
    scanned_at    REAL NOT NULL DEFAULT 0,
    detail        TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (learner_id) REFERENCES learner(id)
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_course ON course(learner_id, ext_id, clazzid);
CREATE INDEX IF NOT EXISTS idx_course_learner ON course(learner_id);

CREATE TABLE IF NOT EXISTS chapter_completion (
    learner_id  INTEGER NOT NULL REFERENCES learner(id) ON DELETE CASCADE,
    course_id   TEXT NOT NULL,
    clazz_id    TEXT NOT NULL,
    cpi         TEXT NOT NULL,
    chapter_id  TEXT NOT NULL,
    catalog_signature TEXT NOT NULL,
    PRIMARY KEY (learner_id, course_id, clazz_id, cpi, chapter_id)
);

-- 跨进程的小配置（键值）。目前只放「可见浏览器用号池里哪个号当身份」，
-- 放内存里的问题是服务一重启选择就丢了（实测：设完 → 重启 → 回到 brushctl）。
CREATE TABLE IF NOT EXISTS app_setting (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"""

# 老库升级：缺列就补（CREATE TABLE IF NOT EXISTS 不会改已有表）
MIGRATIONS = [
    ("course", "chapter_count", "INTEGER NOT NULL DEFAULT 0"),
    ("course", "work_count", "INTEGER NOT NULL DEFAULT -1"),
    ("course", "exam_count", "INTEGER NOT NULL DEFAULT -1"),
    ("course", "done_chapters", "INTEGER NOT NULL DEFAULT 0"),
    ("course", "closed", "INTEGER NOT NULL DEFAULT 0"),
    # 同一位学习者刷课队列里的顺序（越小越先刷）；一个学习者可以排多门课
    ("task", "queue_pos", "INTEGER NOT NULL DEFAULT 0"),
    # 用户手动隐藏的课程（和自动判定的 closed 分开：closed 是"已结课"，
    # hidden 是我自己不想在列表里看到它）
    ("course", "hidden", "INTEGER NOT NULL DEFAULT 0"),
    # 平台自带的「任务点进度」：扫描时从 mooc2-ans 课程页抓
    ("course", "job_done", "INTEGER NOT NULL DEFAULT 0"),
    ("course", "job_total", "INTEGER NOT NULL DEFAULT 0"),
    ("course", "job_percent", "INTEGER NOT NULL DEFAULT 0"),
    ("course", "job_scanned", "INTEGER NOT NULL DEFAULT 0"),
    # 号池：测活时服务端回的昵称与 energy。**energy 只是服务端自报值，不是真实剩余次数**
    # （三个号 userinfo 全回 energy=20，而同时三个号的 solve 全回 errNo=4002
    #  「今日AI解题次数已达上限」，当日已用却分别是 14/18/23 次）。
    # -1 = 还没测过。UI 只把它当参考值，判活/判额度都不看它。
    ("dx_account", "energy", "INTEGER NOT NULL DEFAULT -1"),
    ("dx_account", "uname", "TEXT NOT NULL DEFAULT ''"),
    ("dx_account", "probed_at", "REAL NOT NULL DEFAULT 0"),
    # 最后一次确认「今日额度打光」（errNo=4002）的时间戳。0 = 本额度日没打光过。
    # 这是唯一可信的额度信号：4002 是服务端自己说的，比 energy / daily_used 都准。
    # 过了 00:00:05（Asia/Shanghai）自动视为失效，不用手动清。
    ("dx_account", "quota_exhausted_at", "REAL NOT NULL DEFAULT 0"),
]


class Database:
    def __init__(self, path: str | None = None) -> None:
        self.path = path or get_config().db.path
        self._local = threading.local()
        with self.conn() as c:
            c.executescript(SCHEMA)
            self._migrate(c)

    @staticmethod
    def _migrate(c: sqlite3.Connection) -> None:
        for table, column, decl in MIGRATIONS:
            cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
            if cols and column not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=10, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA foreign_keys=ON")
            # WAL 模式推荐 synchronous=NORMAL：默认的 FULL 每次提交都 fsync，
            # 在群晖机械盘 / 网络卷上实测一次提交 300~500ms（加/删任务、写事件
            # 都会明显卡顿）；NORMAL 只在 checkpoint 时 fsync，掉电最多丢最后
            # 几次提交，不会损坏数据库。
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.c = c
        return c

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")

    def rows(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        return list(self.conn().execute(sql, args).fetchall())

    def one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        return self.conn().execute(sql, args).fetchone()

    def exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        return self.conn().execute(sql, args)


def j(d: Any) -> str:
    return json.dumps(d, ensure_ascii=False, separators=(",", ":"))


def uj(s: Any, default: Any = None) -> Any:
    """把库里存的 JSON 文本解成对象；已经是对象/数组就原样返回。

    「原样返回」这条很重要：很多调用方既可能是「刚读出来的 JSON 文本」，
    也可能是「已经解析好的 list」。对非字符串直接 `json.loads` 会抛
    `TypeError: the JSON object must be str, bytes or bytearray, not list`。
    """
    if s is None or s == "":
        return default if default is not None else {}
    if not isinstance(s, (str, bytes, bytearray)):
        return s
    try:
        return json.loads(s)
    except (json.JSONDecodeError, TypeError):
        return default if default is not None else {}


_db: Database | None = None
_lock = threading.Lock()


def db() -> Database:
    global _db
    with _lock:
        if _db is None:
            _db = Database()
        return _db


def now() -> float:
    return time.time()


# ---------------------------------------------------------------- 事件保留

# 事件表里 95% 是进度 tick（每 5 秒一条）。不设上限的话，一个号跑一周就是
# 几十万行、WAL 涨到主库好几倍（实测 WAL 4.2 MB > 主库 2.9 MB，从不 checkpoint）。
EVENT_KEEP_DAYS = 3.0
EVENT_KEEP_ROWS = 20000


def prune_events(keep_days: float = EVENT_KEEP_DAYS,
                 keep_rows: int = EVENT_KEEP_ROWS) -> int:
    """删掉过期的事件，并把 WAL 交还给系统。

    保留策略有两条，按「更宽松的那条」生效：
      1. 按时间：早于 keep_days 天的行删掉；
      2. 按行数：无论如何只留最新 keep_rows 行（防止一天内灌爆）。

    **正在跑的任务的事件永远不会被删** —— 不管按时间还是按行数。以前按行数
    删是 `ORDER BY id ASC` 全局取最早的一批，一个跑了十几小时的长任务，它开头
    的事件（章节计划、被踢、换号）会被后来的任务挤掉，面板上「这任务到底干了
    什么」就断层了。现在先把 `state='running'` 的 task_id 挑出来排除掉。
    """
    c = db()
    cutoff = now() - max(0.1, keep_days) * 86400.0
    total = 0
    n = c.exec(
        "DELETE FROM task_event WHERE ts < ?"
        " AND task_id NOT IN (SELECT id FROM task WHERE state='running')", (cutoff,))
    total += max(0, n.rowcount or 0)
    row = c.one("SELECT COUNT(*) n FROM task_event"
                " WHERE task_id NOT IN (SELECT id FROM task WHERE state='running')")
    extra = int(row["n"] or 0) - max(1000, keep_rows)
    if extra > 0:
        m = c.exec(
            "DELETE FROM task_event WHERE task_id NOT IN"
            " (SELECT id FROM task WHERE state='running') AND id IN"
            " (SELECT id FROM task_event WHERE task_id NOT IN"
            " (SELECT id FROM task WHERE state='running') ORDER BY id ASC LIMIT ?)",
            (extra,))
        total += max(0, m.rowcount or 0)
    if total:
        # PASSIVE：不阻塞其它连接，跑一次就能把 WAL 里已提交的页并回主库。
        # 不用 TRUNCATE —— 它在有其它读者时会等到 busy_timeout 才失败。
        try:
            c.conn().execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.Error:
            pass
    return total