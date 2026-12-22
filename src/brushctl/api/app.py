"""控制面：REST + Web 控制台。"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import threading
import time

import httpx
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               RedirectResponse, Response)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..config import get_config, save_config
from ..db import db, j, now, prune_events, uj
from ..engine.scheduler import scheduler
from ..engine.tasks import PLATFORM_PRESETS, REGISTRY
from ..farm import qbank
from ..gateway.dxst_proxy import router as dxst_router
from ..pool.quota import _next_midnight, pool
from ..protocol.client import close_shared_client
from . import profiles
from .browse import browse_manager
from .login import PLATFORMS, login_manager

app = FastAPI(title="brushctl", version="0.2.0")
app.include_router(dxst_router)

WEB = Path(__file__).resolve().parent.parent / "web"


# 静态挂载只能给 ETag/Last-Modified，Chromium 会按"文件有多旧就缓存多久"直接
# 吃本地副本，改了 CSS 用户还是看老界面。index 自己发：注入文件 mtime 当版本号，
# 改动自动换 URL，再配 no-store，不用教用户按 Ctrl+F5。
_INDEX = WEB / "index.html"


def _ui_version() -> int:
    try:
        return int(max(p.stat().st_mtime for p in WEB.iterdir() if p.is_file()))
    except (OSError, ValueError):
        return 0


@app.get("/ui/", include_in_schema=False)
@app.get("/ui/index.html", include_in_schema=False)
def _ui_index() -> HTMLResponse:
    html = _INDEX.read_text(encoding="utf-8") if _INDEX.exists() else "<h1>UI 缺失</h1>"
    html = html.replace("?v=0", f"?v={_ui_version()}")
    return HTMLResponse(html, headers={"Cache-Control": "no-store, must-revalidate"})


if WEB.exists():
    app.mount("/ui", StaticFiles(directory=str(WEB), html=False), name="ui")


# ---------------------------------------------------------------- 鉴权
# `server.token` 是真正的访问闸门，不只是配置回显项。docker 版默认
# `host: 0.0.0.0`，不校验它等于把全部账号信息与「关机」按钮暴露给局域网：
#   * token 非空 → 所有 /api/* 必须带 `X-Brush-Token` 头（或 ?token= 查询串）
#   * token 为空 → 只放行本机回环（127.0.0.1/::1），外网一律 401 并提示去配 token
# `/ui/` 静态资源不拦（那是页面本身，不含数据）；`/dxst/` 反代也不拦（插件在调）。

LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}


def _client_host(request: Request) -> str:
    c = request.client
    return (c.host if c else "") or ""


def _token_ok(request: Request) -> bool:
    # `server.open: true` = 明确关掉口令（自家 NAS 给手机/平板用）。
    if get_config().server.open:
        return True
    token = (get_config().server.token or "").strip()
    if not token:
        return _client_host(request) in LOOPBACK
    got = (request.headers.get("x-brush-token")
           or request.query_params.get("token") or "").strip()
    return got == token


# 控制台静态资源别让浏览器自己做启发式缓存：文件刚改过，页面还拿着旧 CSS
# 不放（StaticFiles 只给 ETag/Last-Modified，Chromium 会按"文件多旧就缓存多久"
# 直接吃本地副本），用户看到的就是改版前的界面。这里一律要求回源校验。
@app.middleware("http")
async def _nocache_ui_mw(request: Request, call_next):
    resp = await call_next(request)
    if request.url.path.startswith("/ui") and "cache-control" not in resp.headers:
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    return resp


@app.middleware("http")
async def _auth_mw(request: Request, call_next):
    path = request.url.path
    # `/dxst/*` 由打过补丁的扩展调用，扩展没法带自定义头（它只会拼固定 URL），
    # 所以这里不能套 token。但它是**借号池打真上游**的接口，绝不能给外网用：
    # 只允许本机回环访问。以前 host 改成 0.0.0.0 之后，任何能连到这个端口的
    # 人都能白嫖号池额度，还能靠 errNo=-2/-4 反推池里有多少号。
    if path.startswith("/dxst"):
        if _client_host(request) in LOOPBACK:
            return await call_next(request)
        return JSONResponse({"errNo": -5, "msg": "dxst proxy is loopback-only"},
                            status_code=403)
    # 自动生成的文档是内部调试用的，别默认挂在外网上（FastAPI 默认是公开的）。
    if path in ("/docs", "/redoc", "/openapi.json"):
        if _token_ok(request):
            return await call_next(request)
        return JSONResponse({"detail": "文档接口只允许本机或带 token 的调用"},
                            status_code=401)
    if not path.startswith("/api/"):
        return await call_next(request)
    if _token_ok(request):
        return await call_next(request)
    token = (get_config().server.token or "").strip()
    detail = ("需要 X-Brush-Token 头（值见 config.yaml 的 server.token）"
              if token else "未配置 server.token 时只允许本机访问；"
                            "要给别的机器用请先在 config.yaml 里设一个 token")
    return JSONResponse({"detail": detail}, status_code=401)


# ---------------------------------------------------------------- 模型

class AccountIn(BaseModel):
    label: str
    cookie: str = Field(description="Cookie 头原文：DXUSS=xxx; ...")
    uid: str | None = None
    vip: bool = False


class LearnerIn(BaseModel):
    label: str
    platform: str
    cookies: list[dict[str, Any]] = Field(default_factory=list)
    source_cookie: str | None = Field(default=None, description="平台 Cookie 头原文")
    extra: dict[str, Any] = Field(default_factory=dict)


class LabelIn(BaseModel):
    """只改备注名。"""
    label: str


class LabelIn(BaseModel):
    """只改备注名。"""
    label: str


class TaskIn(BaseModel):
    learner_id: int
    kind: str = "brush"
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = 100
    delay_s: int = 0


class ScanIn(BaseModel):
    deep: int = Field(default=0, description="已废弃，保留仅为兼容旧调用")


class LoginIn(BaseModel):
    platform: str
    label: str
    url: str | None = None
    # 账号密码登录（目前只有学习通支持）。不给就走平台默认的 qr / window 通道。
    # 这两个字段只在这个请求里存在，LoginManager 转给 Session 后立刻在内存里
    # 用完即抹，不落库、不写日志。
    account: str = ""
    password: str = ""


class LoginSaveIn(BaseModel):
    target: str | None = Field(default=None, description="pool / learner，默认按平台")
    label: str | None = None
    platform: str | None = None


class SettingsIn(BaseModel):
    headless: bool | None = None
    slots: int | None = None
    # 面板口令。留空 = 不改；显式传 "" 才是清空（见 set_settings）。
    token: str | None = None


class ProfilesCleanIn(BaseModel):
    names: list[str] = Field(default_factory=list, description="档案目录名")
    mode: str = Field(default="cache", description="cache = 只清缓存；all = 连登录态一起删")


class BankDelIn(BaseModel):
    keys: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------- 账号池

@app.get("/api/pool")
def pool_list() -> dict[str, Any]:
    return {"stats": pool.stats(), "accounts": pool.list()}


@app.post("/api/pool")
def pool_add(a: AccountIn) -> dict[str, Any]:
    try:
        aid = pool.add(a.label, a.cookie, a.uid, a.vip)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc)) from exc
    return {"id": aid}


def _clean_label(label: str) -> str:
    name = (label or "").strip()
    if not name:
        raise HTTPException(400, "备注不能为空")
    if len(name) > 40:
        raise HTTPException(400, "备注太长（最多 40 个字）")
    return name


@app.patch("/api/pool/{aid}")
def pool_rename(aid: int, body: LabelIn) -> dict[str, Any]:
    """改号池账号的备注名（原来只能删了重加）。"""
    name = _clean_label(body.label)
    if not db().one("SELECT 1 FROM dx_account WHERE id=?", (aid,)):
        raise HTTPException(404, "账号不存在")
    if db().one("SELECT 1 FROM dx_account WHERE label=? AND id<>?", (name, aid)):
        raise HTTPException(409, f"备注「{name}」已被别的账号占用")
    db().exec("UPDATE dx_account SET label=? WHERE id=?", (name, aid))
    return {"ok": True, "id": aid, "label": name}


def _clean_label(label: str) -> str:
    name = (label or "").strip()
    if not name:
        raise HTTPException(400, "备注不能为空")
    if len(name) > 40:
        raise HTTPException(400, "备注太长（最多 40 个字）")
    return name


@app.patch("/api/pool/{aid}")
def pool_rename(aid: int, body: LabelIn) -> dict[str, Any]:
    """改号池账号的备注名（原来只能删了重加）。"""
    name = _clean_label(body.label)
    if not db().one("SELECT 1 FROM dx_account WHERE id=?", (aid,)):
        raise HTTPException(404, "账号不存在")
    if db().one("SELECT 1 FROM dx_account WHERE label=? AND id<>?", (name, aid)):
        raise HTTPException(409, "备注「%s」已被别的账号占用" % name)
    db().exec("UPDATE dx_account SET label=? WHERE id=?", (name, aid))
    return {"ok": True, "id": aid, "label": name}


@app.delete("/api/pool/{aid}")
def pool_del(aid: int) -> dict[str, str]:
    pool.delete(aid)
    return {"ok": "1"}


@app.post("/api/pool/{aid}/reset")
def pool_reset(aid: int) -> dict[str, Any]:
    """手动重置：清冷却、清计数。但**清不掉「今天已打光」**。

    不能无脑 `set_status(active)` + `daily_used=0`：那会让一个服务端已经判 4002
    的号重新进轮转，下一个任务再撞一次 4002，白烧一轮换号。额度这条由
    quota_exhausted_at 守着（见 pool.acquire），
    重置只影响「我们自己统计的计数」。
    """
    pool.set_status(aid, "active", 0)
    db().exec("UPDATE dx_account SET daily_used=0, fail_count=0 WHERE id=?", (aid,))
    out: dict[str, Any] = {"ok": "1"}
    if pool.quota_spent(aid):
        # 状态改回 active 了，但 acquire 仍会跳过它，这里如实说明，别让人以为能用了
        out["notice"] = "这个号今天已经被服务端判过额度用尽，重置只清了计数，明天 0 点后才能再借"
        out["quota_spent_today"] = True
    return out


@app.post("/api/pool/{aid}/browser-login")
def pool_browser_login(aid: int) -> dict[str, Any]:
    """让「可见浏览器」用这个号池账号的身份登录插件。

    只设定**身份来源**，不动号池状态：
      * `/dxapp/pc/userinfo` 之后会返回这个号从上游真查到的身份
        （名字 / uid / vip / energy 都是上游原话）；
      * 下一次「打开学习者浏览器」时，这个号的 Cookie 会被播进去，
        窗口里直接打开 daxuesoutijiang.com 也是登录态。

    ⚠️ 这**不会**把解题额度锁死在这个号上：`/dxai/**` 仍然按号池轮转借号。
    身份只是"面板上显示谁"，不是"只用谁的额度"。
    """
    from ..gateway.dxst_proxy import get_browser_account, set_browser_account
    prev = get_browser_account()
    if aid <= 0:
        set_browser_account(None)
        return {"ok": "1", "account": None, "notice": "已取消：窗口回到默认身份"}
    row = next((a for a in pool.list(include_cookies=True) if a.get("id") == aid), None)
    if not row:
        raise HTTPException(404, f"号池里没有 #{aid}")
    set_browser_account(aid)
    out: dict[str, Any] = {
        "ok": "1", "account": aid, "label": row.get("label"),
        "previous": prev,
        "notice": f"已设为 #{aid} {row.get('label')}；重开「打开浏览器」生效",
    }
    if (row.get("status") or "") != "active":
        out["notice"] += f"（注意：这个号当前状态是 {row.get('status')}）"
    return out


@app.post("/api/pool/{aid}/probe")
def pool_probe(aid: int) -> dict[str, Any]:
    """真打一次 userinfo，看这个号还活着没。

    ⚠️ **不要用返回里的 energy 判断额度**。2026-11-30 实测：三个号
    `userinfo` 全部回 `energy: 20`，而它们的 `solve` 全部回
    `errNo=4002 今日AI解题次数已达上限`，同日已用 14/18/23 次各不相同 ——
    说明 energy 是服务端的占位值，不是真实剩余次数。照它判活会把已经打光的号
    重新置回 active，界面显示「可用 · 剩余 20」，一搜就 4002。

    现在测活只判定「Cookie 还有效吗」（isGuest / uid=0 / 3 / 303），
    额度这条完全交给 `quota_exhausted_at`（由真实 4002 写入，见 pool.release）。
    """
    from ..protocol.client import DxstClient
    row = db().one("SELECT * FROM dx_account WHERE id=?", (aid,))
    if not row:
        raise HTTPException(404, "账号不存在")
    cookies = {c["name"]: c["value"] for c in (uj(row["cookies"]) or [])}
    if not cookies:
        return {"ok": False, "errNo": -5, "message": "这个号没有 Cookie"}

    try:
        resp = DxstClient(cookies, timeout=20).userinfo()
    except Exception as exc:                      # noqa: BLE001
        return {"ok": False, "errNo": -3, "message": f"{type(exc).__name__}: {exc}"}

    if not resp.ok:
        errno = int(resp.errno)
        if errno in (3, 303):
            pool.set_status(aid, "dead", 0)
            return {"ok": False, "errNo": errno, "message": "登录失效，要重新加号"}
        return {"ok": False, "errNo": errno,
                "message": f"上游 errNo={errno}：{resp.raw.get('errstr') or resp.raw.get('msg') or ''}"}

    data = resp.data or {}
    uid = str(data.get("uid") or "")
    uname = str(data.get("uname") or "")
    energy = int(data.get("energy") or 0)
    guest = bool(data.get("isGuest")) or uid in ("", "0")
    db().exec("UPDATE dx_account SET uid=?, uname=?, energy=?, probed_at=? WHERE id=?",
              (uid or None, uname, energy, now(), aid))
    if guest:
        pool.set_status(aid, "dead", 0)
        return {"ok": False, "errNo": -6, "guest": True, "energy": 0, "quota_spent_today": False,
                "message": "Cookie 已失效（服务端把它当游客），要重新登录这个号"}

    spent = pool.quota_spent(aid)
    if spent:
        # 今天已经被 4002 判过：状态保持 cooling，测活不改它，也不谎报「剩余 20」
        pool.set_status(aid, "cooling", _next_midnight())
        return {"ok": True, "errNo": 0, "uid": uid, "uname": uname, "energy": energy,
                "quota_spent_today": True,
                "message": f"{uname} · Cookie 有效，但今日额度已被服务端判定用尽，明天 0 点恢复"}
    # 没被 4002 判过：Cookie 有效就是 active。energy 只回显，不参与判断。
    pool.set_status(aid, "active", 0)
    return {"ok": True, "errNo": 0, "uid": uid, "uname": uname, "energy": energy,
            "quota_spent_today": False,
            "message": f"{uname} · Cookie 有效（服务端自报 energy={energy}，仅供参考）"}


# ---------------------------------------------------------------- 学习者

@app.get("/api/learners")
def learners() -> list[dict[str, Any]]:
    rows = []
    for r in db().rows("SELECT * FROM learner ORDER BY id"):
        d = dict(r)
        ck = uj(d.pop("cookies", None), []) or []
        d["cookie_names"] = sorted({c["name"] for c in ck})[:12]
        d["cookie_count"] = len(ck)
        st = db().one("SELECT COUNT(*) n, MAX(scanned_at) t FROM course"
                      " WHERE learner_id=? AND COALESCE(closed,0)=0"
                      " AND COALESCE(hidden,0)=0", (d["id"],))
        d["course_count"] = st["n"] if st else 0
        d["scanned_at"] = st["t"] if st else 0
        rows.append(d)
    return rows


@app.post("/api/learners")
def learner_add(l: LearnerIn) -> dict[str, Any]:
    cookies = l.cookies
    if not cookies and l.source_cookie:
        from ..protocol.client import parse_cookie_header
        cookies = [{"name": k, "value": v} for k, v in parse_cookie_header(l.source_cookie).items()]
    # 同名学习者视为「重新登录」：覆盖 Cookie，不新建行
    db().exec(
        "INSERT INTO learner(label,platform,cookies,extra,created_at) VALUES(?,?,?,?,?)"
        " ON CONFLICT(label) DO UPDATE SET platform=excluded.platform, cookies=excluded.cookies,"
        " extra=excluded.extra",
        (l.label, l.platform, j(cookies), j(l.extra), now()))
    row = db().one("SELECT id FROM learner WHERE label=?", (l.label,))
    lid = row["id"] if row else 0
    if lid and cookies:
        kick_scan(lid)
    return {"id": lid}


@app.patch("/api/learners/{lid}")
def learner_rename(lid: int, body: LabelIn) -> dict[str, Any]:
    """改学习者备注名（账号本身不动，Cookie 也保留）。"""
    name = _clean_label(body.label)
    if not db().one("SELECT 1 FROM learner WHERE id=?", (lid,)):
        raise HTTPException(404, "学习者不存在")
    if db().one("SELECT 1 FROM learner WHERE label=? AND id<>?", (name, lid)):
        raise HTTPException(409, f"备注「{name}」已被别的学习者占用")
    db().exec("UPDATE learner SET label=? WHERE id=?", (name, lid))
    return {"ok": True, "id": lid, "label": name}


@app.patch("/api/learners/{lid}")
def learner_rename(lid: int, body: LabelIn) -> dict[str, Any]:
    """改学习者备注名（账号本身不动，Cookie 也保留）。"""
    name = _clean_label(body.label)
    if not db().one("SELECT 1 FROM learner WHERE id=?", (lid,)):
        raise HTTPException(404, "学习者不存在")
    if db().one("SELECT 1 FROM learner WHERE label=? AND id<>?", (name, lid)):
        raise HTTPException(409, "备注「%s」已被别的学习者占用" % name)
    db().exec("UPDATE learner SET label=? WHERE id=?", (name, lid))
    return {"ok": True, "id": lid, "label": name}


@app.delete("/api/learners/{lid}")
def learner_del(lid: int) -> dict[str, str]:
    with db().tx() as c:
        if c.execute("SELECT 1 FROM task WHERE learner_id=? LIMIT 1", (lid,)).fetchone():
            raise HTTPException(409, "该学习者仍有任务记录，请先清理任务记录")
        c.execute("DELETE FROM course WHERE learner_id=?", (lid,))
        c.execute("DELETE FROM learner WHERE id=?", (lid,))
    return {"ok": "1"}


# ---------------------------------------------------------------- 课程（扫描出来的）

@app.get("/api/courses")
def courses(learner_id: int | None = None, include_closed: int = 0,
            include_hidden: int = 0) -> list[dict[str, Any]]:
    sql = ("SELECT c.*, l.label AS learner_label FROM course c"
           " LEFT JOIN learner l ON l.id=c.learner_id")
    where, args = [], ()
    if learner_id:
        where.append("c.learner_id=?")
        args += (learner_id,)
    if not include_closed:
        where.append("COALESCE(c.closed,0)=0")   # 已结课的默认不出现在界面上
    if not include_hidden:
        where.append("COALESCE(c.hidden,0)=0")   # 手动隐藏的默认也不显示
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY c.learner_id, c.name"
    return [dict(r) for r in db().rows(sql, args)]


@app.post("/api/courses/{cid}/hide")
def course_hide(cid: int, hidden: int = Query(1, ge=0, le=1)) -> dict[str, Any]:
    """手动隐藏/取消隐藏一门课。

    与 `closed` 分开存：`closed` 是扫描时按「课程已结束」自动判定的，重扫会
    覆盖；`hidden` 只由用户点出来，`scan.save_courses` 的 UPSERT 不碰它，
    所以重扫不会把手动隐藏的课又放出来。
    """
    if not db().one("SELECT id FROM course WHERE id=?", (cid,)):
        raise HTTPException(404, "课程不存在")
    db().exec("UPDATE course SET hidden=? WHERE id=?", (hidden, cid))
    return {"ok": "1", "id": cid, "hidden": hidden}


@app.post("/api/learners/{lid}/scan")
def learner_scan(lid: int, body: ScanIn | None = None) -> dict[str, Any]:
    """打开新版「总课程」页，把全部课程和任务点进度写进数据库。

    只读一次总课程页（每张课程卡直接带「任务点进度」，页面再批量查一次
    `stu-job-info`），不再逐门点进课程、也不读作业/考试。`body.deep` 已废弃。
    """
    from ..farm import scan

    if not db().one("SELECT id FROM learner WHERE id=?", (lid,)):
        raise HTTPException(404, "learner 不存在")
    label = db().one('SELECT label FROM learner WHERE id=?', (lid,))[0] or f'#{lid}'

    def report(message, level='info'):
        try:
            with db().tx() as c:
                c.execute('INSERT INTO task_event(task_id,level,code,message,ts) VALUES(0,?,?,?,?)',
                          (level, 'course_scan', f'【课程扫描 · {label}】{message}', now()))
        except Exception:
            # 日志写入异常不能中断课程保存。
            import logging
            logging.getLogger(__name__).warning('课程扫描进度写入失败')

    report('准备读取总课程页')
    res = scan.scan_learner(lid, deep_limit=0, on_log=report)
    if not res.get("ok"):
        report('已有扫描正在进行，本次未启动' if '已有扫描' in str(res.get('error')) else '扫描中断，请检查账号状态或网络', 'error')
        raise HTTPException(400, str(res.get("error") or "扫描失败"))
    report(f"扫描完成：{res.get('count', 0)} 门课，"
           f"有任务点进度 {res.get('with_progress', 0)} 门")
    return {"ok": 1, "count": res.get("count", 0),
            "with_progress": res.get("with_progress", 0),
            "no_task_points": res.get("no_task_points", 0),
            "closed": res.get("closed", 0),
            "courses": res["courses"]}


@app.post("/api/learners/{lid}/job-progress")
def learner_job_progress(lid: int) -> dict[str, Any]:
    """刷新这个学习者的课程任务点进度（兼容旧接口，现在走新版总课程页）。"""
    from ..farm import scan

    if not db().one("SELECT id FROM learner WHERE id=?", (lid,)):
        raise HTTPException(404, "learner 不存在")
    res = scan.refresh_job_progress(lid)
    if not res.get("ok"):
        raise HTTPException(400, str(res.get("error") or "刷新失败"))
    return {"ok": 1, "scanned": res.get("scanned", 0),
            "total": res.get("total", 0), "courses": scan.courses_of(lid)}


@app.post("/api/courses/{cid}/scan")
def course_scan(cid: int) -> dict[str, Any]:
    """深扫一门课（同步版）：节数 / 作业数 / 考试数 / 任务点进度。

    深扫要开浏览器逐节读任务点，一门课几十秒。它跑在 FastAPI 的同步线程池里，
    `scan.scan_course` 内部是非阻塞抢 `_LOCK`（抢不到就返回错误），所以连点
    不会把 worker 占满。界面用的是 `scan_async`（有进度条），这个接口留给脚本。
    """
    from ..farm import scan

    res = scan.scan_course(cid)
    if not res.get("ok"):
        # 「已有扫描任务在跑」是可预期的并发冲突，用 409 而不是 400
        msg = str(res.get("error") or "扫描失败")
        raise HTTPException(409 if "已有扫描" in msg else 400, msg)
    return res


@app.post("/api/courses/{cid}/scan_async")
def course_scan_async(cid: int) -> dict[str, Any]:
    """深扫一门课（后台 + 实时日志），界面拿 job 轮询 /api/scan/{job}。"""
    from ..farm import scan

    res = scan.start_course_scan(cid)
    if not res.get("ok"):
        raise HTTPException(400, str(res.get("error") or "扫描失败"))
    return res


@app.get("/api/scan/{job}")
def scan_job(job: str) -> dict[str, Any]:
    from ..farm import scan

    st = scan.job_state(job)
    if st is None:
        raise HTTPException(404, "job 不存在（或已过期）")
    return st


# 对外只暴露三种任务类型。`REGISTRY` 里的 `brush_plugin` / `solve_once` /
# `answer_helper` 是内部实现（刷课兜底、额度自检、被 homework/exam 委托），
# 不该出现在下拉里，所以这里不遍历 REGISTRY，只列对外三种。
PUBLIC_KINDS = (
    ("brush", "刷课", "刷视频 + 章节测验任务点"),
    # 一键扫题：把一门课里**已经答对**的章节测验题按文字沉淀进题库。
    # 只读不写 —— 不替你交卷、不重做，所以不会烧重做次数。
    ("scan_quiz", "扫题", "把已答对的章节测验题存进题库（只收全对题）"),
    ("homework", "作业", "暂未接入"),
    ("exam", "考试", "暂未接入"),
)
# 已经接了 handler 但产品上还没放开的类型：下拉里显示为「未接入」，POST 也拒绝。
DISABLED_KINDS = {"homework", "exam"}


@app.get("/api/kinds")
def kinds() -> list[dict[str, Any]]:
    """前端「新建任务」里的类型下拉：只有刷课 / 作业 / 考试三项。

    `ready` 表示这条链路是否真的能建任务。作业和考试虽然已经有 handler
    （委托给插件解题助手），但这条链路还没验收，产品上先关掉。
    """
    out: list[dict[str, Any]] = []
    for kind, label, hint in PUBLIC_KINDS:
        ready = kind in REGISTRY and kind not in DISABLED_KINDS
        out.append({"kind": kind, "label": label,
                    "hint": hint if ready else "暂未接入", "ready": ready})
    return out


# ---------------------------------------------------------------- 任务

@app.get("/api/tasks")
def tasks(state: str | None = None, limit: int = Query(100, le=500)) -> list[dict[str, Any]]:
    sql = ("SELECT t.*, l.label AS learner_label, c.name AS course_name"
           " FROM task t"
           " LEFT JOIN learner l ON l.id=t.learner_id"
           " LEFT JOIN course c ON c.id=CAST(json_extract(t.payload,'$.course_id') AS INTEGER)")
    args: tuple = ()
    if state:
        sql += " WHERE t.state=?"
        args = (state,)
    sql += " ORDER BY t.id DESC LIMIT ?"
    out = []
    for r in db().rows(sql, (*args, limit)):
        d = dict(r)
        p = uj(d.get("payload"), {}) or {}
        d["course_name"] = d.get("course_name") or p.get("course") or ""
        d["queue_pos"] = int(d.get("queue_pos") or 0)
        out.append(d)
    return out


@app.post("/api/tasks")
def task_add(t: TaskIn) -> dict[str, Any]:
    from ..farm import scan

    # 只允许对外暴露的三种类型建任务。brush_plugin / solve_once / answer_helper
    # 是内部实现（兜底、额度自检、被 homework/exam 委托），不让用户直接建。
    allowed = {k for k, _, _ in PUBLIC_KINDS}
    if t.kind not in allowed:
        raise HTTPException(400, f"kind 必须是 {sorted(allowed)} 之一")
    if t.kind in DISABLED_KINDS:
        raise HTTPException(400, f"{t.kind} 暂未接入，目前只支持刷课")
    if not db().one("SELECT id FROM learner WHERE id=?", (t.learner_id,)):
        raise HTTPException(404, "learner 不存在")

    # homework / exam 已经接成「点插件的解题助手整卷作答」，不再拦。

    payload = dict(t.payload)
    qpos = 0
    if t.kind in ("brush", "scan_quiz"):
        # 这两种都要「选一门课」，校验完全一样：
        #   brush      逐节刷视频/任务点
        #   scan_quiz  逐节读成绩页，把**已答对**的题按文字沉淀进题库
        # 扫题同样要 course_id —— 没有课程就无从扫起。
        if t.kind == "brush" and payload.get("quiz_probe_first"):
            payload["do_chapter_test"] = True
        cid = payload.get("course_id")
        if not cid:
            raise HTTPException(
                400, "扫题要先选课程（先在学习者页扫描课程，再选一门）"
                if t.kind == "scan_quiz"
                else "刷课要先选课程（先在学习者页扫描课程，再选一门）")
        course = scan.course_by_id(int(cid))
        if not course:
            raise HTTPException(404, "课程不存在，重新扫描学习者")
        if int(course["learner_id"]) != t.learner_id:
            raise HTTPException(400, "这门课不属于该学习者")
        payload["course_id"] = int(cid)
        payload["course"] = course["name"]
    if t.kind == "brush":
        # Deduplication, queue-position allocation and insertion share an IMMEDIATE
        # transaction so concurrent requests observe each other's committed queue.
        with db().tx() as c:
            dup = c.execute(
                """SELECT id FROM task WHERE learner_id=? AND kind='brush'
                   AND state IN ('queued','running')
                   AND CAST(json_extract(payload,'$.course_id') AS INTEGER)=?""",
                (t.learner_id, int(cid))).fetchone()
            if dup:
                raise HTTPException(
                    400, f"这门课已经在该学习者的队列里（#{dup['id']}），不用重复加")
            tail = c.execute(
                "SELECT COALESCE(MAX(queue_pos),0) m FROM task WHERE learner_id=? AND state IN ('queued','running')",
                (t.learner_id,)).fetchone()
            qpos = int(tail["m"] or 0) + 1
            cur = c.execute(
                """INSERT INTO task(learner_id,kind,payload,state,priority,queue_pos,next_run_at,
                   created_at,updated_at) VALUES(?,?,?, 'queued', ?, ?, ?, ?, ?)""",
                (t.learner_id, t.kind, j(payload), t.priority, qpos,
                 now() + t.delay_s, now(), now()))
        return {"id": cur.lastrowid, "queue_pos": qpos}

    cur = db().exec(
        """INSERT INTO task(learner_id,kind,payload,state,priority,queue_pos,next_run_at,
           created_at,updated_at) VALUES(?,?,?, 'queued', ?, 0, ?, ?, ?)""",
        (t.learner_id, t.kind, j(payload), t.priority,
         now() + t.delay_s, now(), now()))
    return {"id": cur.lastrowid, "queue_pos": 0}


@app.post("/api/tasks/{tid}/move")
def task_move(tid: int, dir: str = Query("up", pattern="^(up|down)$")) -> dict[str, Any]:
    """在同一个学习者的队列里上移/下移一格（交换 queue_pos）。"""
    row = db().one("SELECT * FROM task WHERE id=?", (tid,))
    if not row:
        raise HTTPException(404, "任务不存在")
    if row["state"] == "running":
        raise HTTPException(400, "这条任务正在跑，它已经在队首，不用调位置")
    if row["state"] != "queued":
        raise HTTPException(400, f"{row['state']} 的任务不在队列里")
    # 只跟队列里的（queued）换位置 —— 正在跑的不能动，否则会把当前任务挤下去
    peers = db().rows(
        """SELECT id, queue_pos FROM task WHERE learner_id=? AND state='queued'
           ORDER BY queue_pos ASC, id ASC""", (row["learner_id"],))
    ids = [int(p["id"]) for p in peers]
    if tid not in ids:
        raise HTTPException(400, "这条任务已经不在活动队列里")
    i = ids.index(tid)
    j2 = i - 1 if dir == "up" else i + 1
    if j2 < 0 or j2 >= len(ids):
        # 已经在队首/队尾：不算失败，但也要把顺序回给前端（否则调用方拿不到
        # `order` 字段，得自己再拉一次 /api/tasks）。
        return {"ok": "1", "moved": 0, "order": ids}
    # 直接按目标顺序整体重编号，而不是只交换两条的 queue_pos。
    # 交换法在 queue_pos 有重复值时（并发插入、老数据）会变成「换了等于没换」，
    # 而且重编号后顺序永远跟列表看到的完全一致。
    order = list(ids)
    order[i], order[j2] = order[j2], order[i]
    with db().tx() as c:
        for pos, tid2 in enumerate(order, 1):
            c.execute("UPDATE task SET queue_pos=?, updated_at=? WHERE id=?",
                      (pos, now(), tid2))
    return {"ok": "1", "moved": 1, "order": order}


@app.post("/api/tasks/{tid}/cancel")
async def task_cancel(tid: int) -> dict[str, Any]:
    """先持久化取消状态，再在事件循环内打断本地任务。"""
    await asyncio.to_thread(_cancel_task_state, tid)
    stopped = scheduler.cancel_local(tid)
    return {"ok": "1", "state": "cancelled", "stopped": stopped}


def _cancel_task_state(tid: int) -> None:
    row = db().one("SELECT state FROM task WHERE id=?", (tid,))
    if not row:
        raise HTTPException(404, "任务不存在")
    if row["state"] in ("done", "failed", "cancelled"):
        raise HTTPException(400, f"任务已经结束（{row['state']}），没什么可取消的")
    cur = db().exec("""UPDATE task SET state='cancelled', last_error='用户取消',
                 lease_owner=NULL, lease_until=0, updated_at=?
                 WHERE id=? AND state IN ('queued','running','blocked')""", (now(), tid))
    if not cur.rowcount:
        raise HTTPException(409, "任务状态刚刚变了，刷新一下再试")


@app.post("/api/tasks/{tid}/retry")
def task_retry(tid: int) -> dict[str, str]:
    """把已停止的任务重新放入队列；刷课检查和状态变更原子提交。"""
    with db().tx() as c:
        row = c.execute("SELECT * FROM task WHERE id=?", (tid,)).fetchone()
        if not row:
            raise HTTPException(404, "任务不存在")
        if row["state"] == "running":
            raise HTTPException(400, "任务正在跑，先点「取消」再重试")
        payload = uj(row["payload"], {}) or {}
        qpos = int(row["queue_pos"] or 0)
        if row["kind"] == "brush":
            course_id = payload.get("course_id")
            if course_id is not None:
                dup = c.execute(
                    """SELECT id FROM task WHERE learner_id=? AND kind='brush'
                       AND state IN ('queued','running') AND id<>?
                       AND CAST(json_extract(payload,'$.course_id') AS INTEGER)=?""",
                    (row["learner_id"], tid, int(course_id))).fetchone()
                if dup:
                    raise HTTPException(
                        400, f"这门课已经在该学习者的队列里（#{dup['id']}），不用重复加")
            tail = c.execute(
                "SELECT COALESCE(MAX(queue_pos),0) m FROM task WHERE learner_id=? AND state IN ('queued','running')",
                (row["learner_id"],)).fetchone()
            qpos = int(tail["m"] or 0) + 1
        cur = c.execute("""UPDATE task SET state='queued', queue_pos=?, next_run_at=?, attempts=0,
                     progress='{}', last_error=NULL, lease_owner=NULL, lease_until=0, updated_at=?
                     WHERE id=? AND state<>'running'""", (qpos, now(), now(), tid))
        if not cur.rowcount:
            raise HTTPException(409, "任务状态刚刚被别的操作改了，刷新一下再试")
    return {"ok": "1"}


@app.delete("/api/tasks/{tid}")
def task_del(tid: int) -> dict[str, str]:
    """删掉一条任务（含它的事件）。正在跑的必须先取消，避免留下半截浏览器会话。"""
    with db().tx() as c:
        row = c.execute("SELECT state FROM task WHERE id=?", (tid,)).fetchone()
        if not row:
            raise HTTPException(404, "任务不存在")
        if row["state"] == "running":
            raise HTTPException(400, "任务正在跑，先点「取消」，等它停下来再删")
        c.execute("DELETE FROM task_event WHERE task_id=?", (tid,))
        c.execute("DELETE FROM task WHERE id=?", (tid,))
    return {"ok": "1"}


@app.post("/api/tasks/{tid}/events")  # 兼容老前端写法
def task_events_post(tid: int, limit: int = 200) -> list[dict[str, Any]]:
    return task_events(tid, limit)


@app.get("/api/tasks/{tid}/events")
def task_events(tid: int, limit: int = 200) -> list[dict[str, Any]]:
    return [dict(r) for r in db().rows(
        "SELECT * FROM task_event WHERE task_id=? ORDER BY id DESC LIMIT ?", (tid, limit))]


@app.get("/api/events")
def events(limit: int = Query(200, le=1000)) -> list[dict[str, Any]]:
    return [dict(r) for r in db().rows(
        "SELECT * FROM task_event ORDER BY id DESC LIMIT ?", (limit,))]


@app.get("/api/scan-status")
def scan_status() -> dict[str, bool]:
    from ..farm import scan
    return {"busy": scan._LOCK.locked()}


@app.get("/api/stats")
def stats() -> dict[str, Any]:
    by_state = {r["state"]: r["n"] for r in db().rows(
        "SELECT state, COUNT(*) n FROM task GROUP BY state")}
    learners_n = db().one("SELECT COUNT(*) n FROM learner")
    return {"tasks": by_state, "pool": pool.stats(),
            "learners": learners_n["n"] if learners_n else 0,
            "presets": sorted(PLATFORM_PRESETS), "handlers": sorted(REGISTRY),
            "bank": qbank.stats(),
            "platforms": {k: v["name"] for k, v in PLATFORMS.items()}}


@app.get("/api/progress")
def progress() -> list[dict[str, Any]]:
    """按学习者汇总章节进度。旧任务结果仍按原有字段估算。"""
    rows = db().rows(
        """SELECT t.id AS task_id, t.learner_id, t.state, t.queue_pos, t.payload,
                  t.progress, c.name AS course_name, c.chapter_count,
                  l.label AS learner_label, l.platform AS learner_platform
           FROM task t
           JOIN learner l ON l.id = t.learner_id
           LEFT JOIN course c
                  ON c.id = CAST(json_extract(t.payload,'$.course_id') AS INTEGER)
           WHERE t.kind='brush'
           ORDER BY t.learner_id, t.queue_pos ASC, t.id ASC""")
    counts = {int(r["learner_id"]): int(r["n"]) for r in db().rows(
        "SELECT learner_id, COUNT(*) n FROM course"
        " WHERE COALESCE(closed,0)=0 AND COALESCE(hidden,0)=0 GROUP BY learner_id")}

    grouped: dict[int, list[Any]] = {}
    meta: dict[int, tuple[str, str]] = {}
    for r in rows:
        lid = int(r["learner_id"])
        grouped.setdefault(lid, []).append(r)
        meta[lid] = (r["learner_label"], r["learner_platform"])

    out: list[dict[str, Any]] = []
    for lid in sorted(grouped):
        done_ch = total_ch = 0
        cur: dict[str, Any] | None = None
        queue: list[dict[str, Any]] = []
        done_n = 0
        for r in grouped[lid]:
            p = uj(r["payload"], {}) or {}
            pg = uj(r["progress"], {}) or {}
            cname = p.get("course") or r["course_name"] or ""
            plan_total = int(r["chapter_count"] or 0)
            res = pg.get("result") or {}
            if r["state"] == "done" or (r["state"] == "failed" and "completed" in res):
                total = int(res.get("total", plan_total))
                completed = int(res.get("completed", total - int(res.get("left") or 0)))
                total_ch += total
                done_ch += max(0, min(total, completed))
                done_n += int(r["state"] == "done" and completed >= total)
            elif r["state"] == "running":
                tot = int(pg.get("total") or plan_total or 0)
                total_ch += tot
                completed = int(pg.get("completed", int(pg.get("index") or 0) - 1))
                done_ch += max(0, min(tot, completed))
                cur = {"task_id": int(r["task_id"]), "course": cname,
                       "index": int(pg.get("index") or 0), "total": tot,
                       "percent": int(pg.get("percent") or 0),
                       "chapter": pg.get("chapter") or "",
                       "stage": pg.get("stage") or ""}
            elif r["state"] in ("queued", "blocked"):
                total_ch += plan_total
                queue.append({"task_id": int(r["task_id"]), "course": cname,
                              "state": r["state"], "pos": int(r["queue_pos"] or 0)})
        label, platform = meta[lid]
        out.append({
            "learner_id": lid, "label": label, "platform": platform,
            "courses": counts.get(lid, 0),
            "done_tasks": done_n, "queue": queue, "current": cur,
            "chapters_done": done_ch, "chapters_total": total_ch,
            "percent": int(round(done_ch / total_ch * 100)) if total_ch else 0,
        })
    return out


@app.post("/api/shutdown")
def shutdown(request: Request) -> dict[str, Any]:
    """彻底停掉服务（stop.bat 用）。

    只在「本机回环」或「带了正确 token」时放行。缺了这道校验，只要服务绑到
    0.0.0.0，局域网里任何人 POST 一下就能把它关掉。
    """
    host = _client_host(request)
    if not _token_ok(request) and host not in LOOPBACK:
        raise HTTPException(403, "只允许本机或带 token 的调用")

    request_shutdown = getattr(request.app.state, 'request_shutdown', None)
    if request_shutdown is not None:
        timer = threading.Timer(0.4, request_shutdown)
        timer.daemon = True
        timer.start()
        return {"ok": "1", "message": "服务即将退出"}

    def _die() -> None:
        """先走正常退出流程，实在不退出才硬杀。

        直接 `os._exit(0)` 的代价：WAL 不做 checkpoint（-wal 会一直涨）、
        lifespan 的收尾完全不跑、浏览器槽位只能靠 playwright 自己发现父进程
        没了才退出。所以先给主线程发 SIGINT，让 uvicorn 按正常流程收尾
        （关槽位、checkpoint）；30 秒还没退才用 os._exit 兜底，保证 stop.bat
        从来不会卡住。
        """
        import signal
        time.sleep(0.4)
        try:
            signal.raise_signal(signal.SIGINT)
        except Exception:  # noqa: BLE001 平台不支持就退化成硬杀
            os._exit(0)
        time.sleep(30)
        os._exit(0)          # noqa: S301  兜底：uvicorn 自己没停就硬来
    threading.Thread(target=_die, daemon=True).start()
    return {"ok": "1", "message": "服务即将退出"}


@app.get("/api/slots")
def slots() -> dict[str, Any]:
    cfg = get_config()
    # 光看「最近 120 秒有日志」会误判：视频播放时进度日志每 3~5 分钟才一条，
    # 播视频那几分钟槽位会显示成「空闲」，其实浏览器正忙着。
    # 所以：窗口只留 120 秒（谁都不碰就很快变空闲），
    # 另外「正在跑的任务用它最近一次用过的槽位」直接算忙，不看到底多久没写日志。
    busy = {r["slot"] for r in db().rows(
        "SELECT DISTINCT slot FROM task_event WHERE slot IS NOT NULL"
        " AND ts > ?", (now() - 120,))}
    for t in db().rows("SELECT id FROM task WHERE state = 'running'"):
        row = db().one(
            "SELECT slot FROM task_event WHERE task_id = ? AND slot IS NOT NULL"
            " ORDER BY id DESC LIMIT 1", (t["id"],))
        if row and row["slot"] is not None:
            busy.add(row["slot"])
    return {"n": cfg.farm.slots, "headless": cfg.farm.headless,
            "recently_active": sorted(x for x in busy if x is not None)}


# ------------------------------------------------------- 浏览器档案 / 缓存

def _profiles_in_use() -> dict[str, str]:
    """档案目录名 -> 占用原因。三类来源：槽位、可视化浏览、登录向导。"""
    busy: dict[str, str] = {}
    for slot in getattr(scheduler.slots, "slots", []):
        if getattr(slot, "context", None) is not None:
            busy[f"slot{slot.index}"] = "槽位正在开浏览器"
    busy.update(login_manager.profile_usage())
    busy.update(browse_manager.profile_usage())
    return busy


@app.get("/api/profiles")
def profiles_list(refresh: bool = False) -> dict[str, Any]:
    if refresh:                    # 面板「重新统计」按钮：跳过 TTL 快照重扫一遍
        profiles.invalidate()
    return profiles.list_profiles(_profiles_in_use())


@app.post("/api/profiles/clean")
def profiles_clean(body: ProfilesCleanIn) -> dict[str, Any]:
    if body.mode not in ("cache", "all"):
        raise HTTPException(400, "mode 只能是 cache 或 all")
    return profiles.clean(body.names, body.mode, _profiles_in_use())


# ---------------------------------------------------------------- 题库

@app.get("/api/bank")
def bank_list(q: str = "", limit: int = Query(50, ge=1, le=500),
              offset: int = Query(0, ge=0), order: str = "new",
              bare_only: bool = False) -> dict[str, Any]:
    return qbank.browse(q, limit=limit, offset=offset, order=order,
                        bare_only=bare_only)


@app.post("/api/bank/delete")
def bank_delete(body: BankDelIn) -> dict[str, Any]:
    n = qbank.drop(body.keys)
    return {"deleted": n, "count": qbank.stats()["count"]}


@app.post("/api/bank/drop-bare")
def bank_drop_bare() -> dict[str, Any]:
    n = qbank.drop_bare()
    return {"deleted": n, "count": qbank.stats()["count"]}


@app.get("/api/bank/export")
def bank_export(fmt: str = Query("json", pattern="^(json|csv|txt)$")):
    """导出整个题库。`fmt` = json（推荐备份）/ csv（Excel 看）/ txt（人读）。"""
    from fastapi.responses import PlainTextResponse
    import time as _t

    makers = {"json": qbank.export_json, "csv": qbank.export_csv,
              "txt": qbank.export_txt}
    text = makers[fmt]()
    stamp = _t.strftime("%Y%m%d-%H%M")
    name = f"quiz_bank_{stamp}.{fmt}"
    # BOM 只在 CSV 里加（Excel），JSON/TXT 保持干净
    media = {"json": "application/json", "csv": "text/csv",
             "txt": "text/plain"}[fmt]
    return PlainTextResponse(
        text, media_type=f"{media}; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}"'})


class BankImportIn(BaseModel):
    text: str = Field(description="文件内容原文（JSON / CSV / TXT）")
    fmt: str = Field("", description="可留空，按内容自动识别")
    overwrite: bool = Field(False, description="true = 用导入的答案覆盖同题旧答案")
    filename: str = Field("", description="仅用于识别后缀，可留空")


@app.post("/api/bank/import")
def bank_import(body: BankImportIn) -> dict[str, Any]:
    """导入题库，按题干去重。

    * 默认 `overwrite=false`：已有的题**保持原样**，只补新题；
    * `overwrite=true`：同题用导入的答案覆盖（换课/修正时用）；
    * 被拒的条目会带原因返回（裸字母、题干太短…），不静默丢弃。
    """
    fmt = body.fmt or ""
    if not fmt and body.filename:
        fmt = body.filename.rsplit(".", 1)[-1] if "." in body.filename else ""
    res = qbank.import_text(body.text, fmt, overwrite=bool(body.overwrite))
    if res.get("err"):
        raise HTTPException(400, res["err"])
    return res


@app.get("/api/config")
def get_settings() -> dict[str, Any]:
    cfg = get_config()
    return {"slots": cfg.farm.slots, "headless": cfg.farm.headless,
            "extension_dir": str(cfg.farm.extension_dir),
            "host": cfg.server.host, "port": cfg.server.port,
            "autostart": cfg.server.autostart, "locale": cfg.farm.locale,
            "timezone": cfg.farm.timezone,
            # 只回「有没有口令」，不把口令本身吐回前端
            "has_token": bool(cfg.server.token),
            "chromium_args": cfg.farm.resolved_args()}


@app.post("/api/config")
def set_settings(s: SettingsIn) -> dict[str, Any]:
    """改运行参数，**并写回 config.yaml**。

    必须落盘：只改内存单例时界面显示「已保存」，重启又回到 yaml 的老值，
    用户会以为设置没生效。只有真的需要重启才生效的（槽位数）才在 note 里提示。
    """
    from copy import deepcopy

    current = get_config()
    cfg = deepcopy(current)
    if s.headless is not None:
        cfg.farm.headless = s.headless
    if s.slots is not None:
        cfg.farm.slots = max(1, min(8, s.slots))
    if s.token is not None:
        # 空串表示清除口令；仅在磁盘提交成功后更新运行时值。
        cfg.server.token = s.token.strip()
    try:
        p = save_config(cfg)
    except OSError as exc:
        raise HTTPException(500, f"写配置文件失败，运行设置未修改：{exc}") from exc
    current.farm.headless = cfg.farm.headless
    current.farm.slots = cfg.farm.slots
    current.server.token = cfg.server.token
    current.scheduler.platform_exclusive = cfg.scheduler.platform_exclusive
    current.scheduler.task_lease_seconds = cfg.scheduler.task_lease_seconds
    notes: list[str] = [f"已写入 {p.name}"]
    if s.slots is not None:
        notes.append("槽位数需重启服务生效")
    if s.token is not None:
        notes.append("口令已更新，下次请求即按新口令校验"
                     if current.server.token else "口令已清空，仅本机可访问")
    return {"ok": "1", "note": "；".join(notes), "slots": cfg.farm.slots,
            "headless": cfg.farm.headless, "has_token": bool(cfg.server.token)}


# ---------------------------------------------------------------- 可视化登录

@app.get("/api/login/platforms")
def login_platforms() -> dict[str, Any]:
    return {k: {"name": v["name"], "url": v["url"], "marker": v["marker"],
                "target": v["target"], "mode": v.get("mode", "window"),
                # 面板据此显示「用哪个 App 扫」的提示，别写死成搜题酱
                "qr_tip": v.get("qr_tip", ""),
                # 支持账号密码的平台上，面板多显示「账号/密码」两个输入框
                "password_login": bool(v.get("password_login"))}
            for k, v in PLATFORMS.items()}


@app.post("/api/learners/{lid}/browse")
def learner_browse(lid: int, force: int = Query(0, ge=0, le=1)):
    try:
        return browse_manager.open(lid, force=bool(force))
    except KeyError:
        raise HTTPException(404, '学习者不存在')


@app.post('/api/browse/{sid}/screen')
def browser_screen(sid: str, command: dict[str, Any]):
    return JSONResponse(browse_manager.screen(sid, command), headers={'Cache-Control': 'no-store'})


@app.get("/api/browse")
def browse_list():
    return [{k: v for k, v in row.items() if k != 'sid'} for row in browse_manager.list()]


@app.get("/api/browse/{sid}/inspect")
def browse_inspect(sid: str):
    """看一眼这个窗口的真实状态：播进去的搜题酱 cookie / 插件 target / 插件自报身份。

    排查「插件说没登录」时用 —— 三个问题分开看，不要靠猜。
    """
    return browse_manager.inspect(sid)


@app.post("/api/browse/{sid}/close")
def browse_close(sid: str):
    return browse_manager.close(sid)


@app.post("/api/login/start")
def login_start(i: LoginIn) -> dict[str, Any]:
    try:
        return login_manager.start(i.platform, i.label, i.url,
                                   account=i.account, password=i.password)
    except KeyError as exc:
        raise HTTPException(400, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/login/{sid}")
def login_status(sid: str) -> dict[str, Any]:
    try:
        return login_manager.get(sid)
    except KeyError as exc:
        raise HTTPException(404, "session 不存在") from exc


@app.get("/api/login/{sid}/qr")
def login_qr(sid: str):
    """把二维码当图片直接发，前端 <img src> 一挂就行，不用 base64 塞 JSON。"""
    try:
        raw = login_manager.qr_image(sid)
    except KeyError as exc:
        raise HTTPException(404, "session 不存在") from exc
    if not raw:
        raise HTTPException(404, "二维码还没出来")
    try:
        png = base64.b64decode(raw.split(",", 1)[1])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, "二维码解码失败") from exc
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@app.post("/api/login/{sid}/refresh-qr")
def login_refresh_qr(sid: str) -> dict[str, Any]:
    try:
        return login_manager.refresh_qr(sid)
    except KeyError as exc:
        raise HTTPException(404, "session 不存在") from exc
    except RuntimeError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/login/{sid}/capture")
def login_capture(sid: str) -> dict[str, Any]:
    try:
        return login_manager.capture(sid)
    except KeyError as exc:
        raise HTTPException(404, "session 不存在") from exc
    except RuntimeError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/login/{sid}/close")
def login_close(sid: str) -> dict[str, Any]:
    try:
        return login_manager.close(sid)
    except KeyError as exc:
        raise HTTPException(404, "session 不存在") from exc


@app.post("/api/login/{sid}/save")
def login_save(sid: str, body: LoginSaveIn) -> dict[str, Any]:
    try:
        sess = login_manager.sessions[sid]
    except KeyError as exc:
        raise HTTPException(404, "session 不存在") from exc
    try:                       # 入库前再抓一次，保证拿到最新 Cookie
        login_manager.capture(sid)
    except Exception:          # noqa: BLE001  窗口已关也不影响用缓存那份
        pass
    if not sess.cookies:
        raise HTTPException(400, "还没抓到 Cookie，先点“抓取当前 Cookie”")
    platform = body.platform or sess.platform
    target = body.target or PLATFORMS[platform]["target"]
    label = body.label or sess.label
    marker = PLATFORMS[platform]["marker"]
    names = {c["name"] for c in sess.cookies}
    if marker not in names:
        raise HTTPException(400, f"Cookie 里没有登录态 {marker}，先在窗口里登录成功再保存")
    cookies = [{"name": c["name"], "value": c["value"]} for c in sess.cookies]
    if target == "pool":
        aid = pool.add(label, cookies)
        return {"target": "pool", "id": aid, "label": label, "cookies": len(cookies)}
    cur = db().exec(
        "INSERT INTO learner(label,platform,cookies,extra,created_at) VALUES(?,?,?,?,?)"
        " ON CONFLICT(label) DO UPDATE SET platform=excluded.platform,"
        " cookies=excluded.cookies",
        (label, platform, j(cookies), j({}), now()))
    row = db().one("SELECT id FROM learner WHERE label=?", (label,))
    lid = row["id"] if row else cur.lastrowid
    kick_scan(int(lid))        # 登录完立刻把课程扫进库，界面就能选课了
    return {"target": "learner", "id": lid, "label": label, "cookies": len(cookies)}


_SCAN_LOCK = threading.Lock()
# 正在扫的 learner_id。同一学习者重复触发（登录后自动扫 + 用户手点）只跑一次；
# 全库同时最多 `_SCAN_MAX` 条扫描线程，不再无上限地 `Thread().start()`。
_SCAN_RUNNING: set[int] = set()
_SCAN_MAX = 2


def kick_scan(learner_id: int, deep: int = 0) -> None:
    """后台线程扫课程（不阻塞接口）。

    两个约束：
      * 同一 learner 同时在扫就跳过（以前连点几下「扫描」会起好几条浏览器线程，
        每条都占一个 slot96 profile，互相把对方的页面顶掉）；
      * 全局上限 `_SCAN_MAX` 条（扫一门课要开真浏览器、几十秒，线程数必须有界）。
    """
    import threading

    from ..farm import scan

    with _SCAN_LOCK:
        if learner_id in _SCAN_RUNNING:
            return                       # 同一个学习者已经在扫，别重复开浏览器
        if len(_SCAN_RUNNING) >= _SCAN_MAX:
            # 不静默吞掉：写一条事件，用户能在日志页看到「没扫，稍后再点」。
            db().exec("INSERT INTO task_event(level,code,message,ts) VALUES(?,?,?,?)",
                      ("warn", "scan",
                       f"扫描学习者 #{learner_id} 被跳过：已有 {len(_SCAN_RUNNING)} 个扫描在跑", now()))
            return
        _SCAN_RUNNING.add(int(learner_id))

    def run() -> None:
        try:
            res = scan.scan_learner(learner_id, deep_limit=deep)
            if res.get("ok"):
                msg = f"扫描学习者 #{learner_id}：入库 {res.get('count', 0)} 门课"
                level = "info"
            else:
                msg = f"扫描学习者 #{learner_id} 失败：{res.get('error')}"
                level = "error"
            db().exec("INSERT INTO task_event(level,code,message,ts) VALUES(?,?,?,?)",
                      (level, "scan", msg, now()))
        finally:
            with _SCAN_LOCK:
                _SCAN_RUNNING.discard(int(learner_id))

    threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------- 生命周期

@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    from ..gateway.dxst_proxy import set_async_client
    # uvicorn 的 access handler 到这一步一定已经建好了，补挂一次降噪过滤器。
    quiet_access_log()
    gateway_client = httpx.AsyncClient(
        timeout=httpx.Timeout(60.0),
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=30.0),
        follow_redirects=False,
    )
    set_async_client(gateway_client)
    runner = asyncio.create_task(scheduler.start()) if get_config().server.autostart else None
    try:
        await asyncio.to_thread(prune_events)
    except Exception:  # noqa: BLE001  清理失败不该拦住启动
        pass
    try:
        yield
    finally:
        if runner is not None:
            scheduler.stop()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(runner, timeout=20)
        # 登录向导/可视化窗口各自有一条 worker 线程 + playwright 连接。
        # 不关的话每次重启都漏一对（chromium 子进程 + ProactorEventLoop），
        # 用户看到的是「任务管理器里 chrome.exe 越积越多」。
        for name, mgr in (("login", login_manager), ("browse", browse_manager)):
            try:
                await asyncio.to_thread(mgr.shutdown)
            except Exception as exc:  # noqa: BLE001  退出路径，尽力而为
                print(f"[{name}] shutdown failed: {exc}")
        # 共享的 httpx 连接池同样要关，否则 socket 会留到解释器退出才回收。
        try:
            close_shared_client()
        except Exception:  # noqa: BLE001
            pass
        finally:
            set_async_client(None)
            try:
                await gateway_client.aclose()
            except Exception:  # noqa: BLE001
                pass


app.router.lifespan_context = lifespan


# ---------------------------------------------------------------- 日志降噪
# 这几个前缀是**已知的、每次都会有的**探针流量，不是故障：
#
#   * `/dxst/session/oauth/authorize` —— 打过补丁的扩展每 30 秒问一次「要不要
#     登录」，网关按设计把它拦回 501（登录必须人工扫码，见 dxst_proxy 的模块
#     注释）。它一次任务能刷出上百行。
#   * `/hybridaction/…` —— 学习通页面自带的埋点/统计回调，打到本机端口上必然 404。
#
# 不处理的话 `launcher.log` 会被这两类淹掉（实测一次 133 行），真正的错误
# （`TargetClosedError`、上游 502）反而埋在中间看不见 —— 「日志全是错误」的
# 观感有一半来自这里。这里只把这几条 access 记录**丢掉**，HTTP 行为和状态码
# 都不变；要排查网关拦截逻辑时，直接看 `task_event` 或临时把过滤器摘掉即可。
_QUIET_PREFIXES = (
    "/dxst/session/",
    "/hybridaction/",
    "/dxst/dxkits/aisearch/pc/upload",
)


class _QuietAccessFilter:
    """丢掉已知探针的 access log 记录。"""

    _brc_quiet = True

    def filter(self, record) -> bool:
        try:
            args = record.args or ()
            # uvicorn 的 access 记录：args = (client_addr, method, path, http_version, status)
            path = args[2] if len(args) >= 3 else ""
            if isinstance(path, str):
                bare = path.split("?", 1)[0]
                if any(bare.startswith(p) for p in _QUIET_PREFIXES):
                    return False
        except Exception:  # noqa: BLE001  过滤器绝不能把日志本身弄崩
            pass
        return True


def quiet_access_log() -> None:
    """给 uvicorn 的 access logger 挂上降噪过滤器（幂等）。

    `uvicorn.access` 的 handler 是 `Config.configure_logging()` 里按需建的，
    而那一步在 `Server.serve()` 的开头才跑。所以这里**同时**挂在 logger 本身和
    它已有的 handler 上：logger 级过滤器对「由它自己 emit 的记录」直接生效，
    不依赖 handler 何时被创建。lifespan 启动时也会再调一次（那时 handler 一定在了）。
    """
    import logging

    lg = logging.getLogger("uvicorn.access")
    if not any(getattr(f, "_brc_quiet", False) for f in lg.filters):
        lg.addFilter(_QuietAccessFilter())
    for handler in lg.handlers:
        if not any(getattr(f, "_brc_quiet", False) for f in handler.filters):
            handler.addFilter(_QuietAccessFilter())


@app.get("/")
def index() -> RedirectResponse:
    return RedirectResponse("/ui/")


@app.get("/favicon.ico")
def favicon() -> FileResponse:
    ico = WEB / "favicon.ico"
    if ico.exists():
        return FileResponse(ico)
    raise HTTPException(404)
