"""dxst-proxy：给打过补丁的扩展用的「换号反向代理」。

扩展补丁 #1 把 APIHost 改成 http://127.0.0.1:8787/dxst —— 之后扩展发出的每个
业务请求都先到这里，由本模块：

  1. 从号池借一个搜题酱账号
  2. 用那个账号的 Cookie 覆盖掉请求里的 Cookie（扩展自己不需要登录）
  3. 原样转发到真实 APIHost（fkey 签名不涉及 Cookie，不需要重算）
  4. 上游返回 errNo=4002 -> 归还并标记冷却 -> 自动换下一个号重试
  5. 把上游响应原样吐回去，扩展完全无感

不代理登录类接口（/session/*）：登录必须人工扫码，走真实域名。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Request, Response

from ..config import get_config
from ..pool.quota import NoAvailableAccount, pool
from ..protocol.client import ERRNO_NOT_LOGIN, ERRNO_QUOTA, ERRNO_RISK

router = APIRouter(prefix="/dxst")

# Lifespan-managed pool: the app creates and closes it once per process.
_async_client: httpx.AsyncClient | None = None


def set_async_client(client: httpx.AsyncClient | None) -> None:
    global _async_client
    _async_client = client


HOP_HEADERS = {
    "host", "content-length", "connection", "cookie", "origin", "referer",
    "accept-encoding", "transfer-encoding",
}
BLOCKED_PREFIXES = ("session", "dxkits/aisearch/pc/upload")


def _blocked(path: str) -> bool:
    """这些路径不转发（登录态、题干上传）。

    只判 `path.startswith("session")` 不够：`dxkits/aisearch/pc/upload` 是插件把题干
    和学校名送出去的接口（`patches/patch_ext.py` 里 P4b 想停的正是它），必须一起拦。

    但也**不能**直接 `startswith(p)`：`"session"` 会把 `sessionize/...`、
    `sessions_backup/...` 这类无关路径一起误杀。这里按「路径段」比：
    要么整段相等，要么以 `p + "/"` 开头。
    """
    for prefix in BLOCKED_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


def _errno_of(status_code: int, body: bytes) -> int:
    """从上游响应里读出 errNo；读不出来就返回 -1（不是 0）。

    ⚠️ 这里是「这个号这次到底算不算用掉了额度」的唯一判据，判错两头都疼：

    * 判成 0（成功）→ `pool.release(lease, 0)` 给号记一次 ok、`daily_used+1`，
      可扩展拿到的其实是一坨 HTML（网关拦截页、登录跳转页、CDN 错误页）。
    * 判成 -1 → 走 `fail_count` 分支，连续三次才冷却，既不冤枉成功，也不误杀成 dead。

    以前 200 但 body 不是 JSON 时 `except` 里把 errno 落成 0，正是第一种。
    """
    if status_code != 200:
        return -1
    try:
        js: Any = json.loads(body)
    except Exception:  # noqa: BLE001
        return -1
    if not isinstance(js, dict):
        return -1
    try:
        # 上游两种拼写都出现过（`errNo` 是主流，个别老接口写 `errno`），
        # 与 `protocol/client.py` 的 `_request()` 保持一致。
        return int(js.get("errNo", js.get("errno", 0)))
    except (TypeError, ValueError):
        return -1


def _cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


# ---------------------------------------------------------------- 本地假接口
# 刷课/面板需要的几个"配置类"响应，跟解题额度无关。上游在本机网络里打不通时，
# 这些接口一旦 4xx/5xx，插件会拿不到 courseSwitch / userInfo 而直接不干活。
# 所以这几个走本地合成，其它（解题、AI、支付）仍然真打上游。
FAKE_USERINFO = {
    "vipStatus": 1, "uid": 1, "uname": "brushctl", "avatar": "",
    "energy": 9999, "isGuest": False,
}
DEFAULT_CONFIG = {
    "fbUrl": "",
    "needLogin": False,
    "courseSwitch": True,
    "pluginPottomExp": "0",
    "faqUrl": "https://docs.qq.com/aio/p/scxqh44sss1jar6?p=hDbjWku0F3StwUOQ5jB1pt",
}

# 「用号池的哪个号来当身份」—— 由 `POST /api/pool/{id}/browser-login` 设置。
#
# 为什么不直接把真号写进 FAKE_USERINFO：那是**所有**插件实例共用的全局值，
# 而刷课槽位需要"永远已登录、额度无限"的假身份（它自己不调解题接口，解题
# 走号池），只有给人工打开的可见窗口才应该显示真号。所以分两条路：
#
#   * 没设置 → 老行为（假身份 uid=1/brushctl），刷课槽位不受影响；
#   * 设置了 → `/dxapp/pc/userinfo` 返回这个号从上游**真查**到的身份。
#
# 只影响 userinfo 这一个接口，`/dxai/**` 解题请求仍然按号池轮转借号，
# 不会因为"显示成某个号"就锁死只看那个号的额度。
#
# ⚠️ 必须落库（`app_setting` 表）。放模块级变量会随进程重启丢失 ——
# 实测：设成 #9 → 重启服务 → `previous: null`、面板又变回 brushctl。
_SETTING_KEY = "browser_login_account"


def set_browser_account(account_id: int | None) -> None:
    from ..db import db

    val = str(int(account_id)) if account_id else ""
    db().exec(
        "INSERT INTO app_setting(key,value) VALUES(?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (_SETTING_KEY, val))


def get_browser_account() -> int | None:
    from ..db import db

    try:
        row = db().one("SELECT value FROM app_setting WHERE key=?", (_SETTING_KEY,))
    except Exception:  # noqa: BLE001  老库还没建表时不要让网关炸
        return None
    raw = (row["value"] if row else "") or ""
    try:
        return int(raw) if raw.strip() else None
    except ValueError:
        return None


def _real_userinfo() -> dict[str, Any] | None:
    """用被选中的号去上游真查一次身份；查不到就返回 None（退回假身份）。

    失败必须退回而不是报错：插件拿不到 userInfo 会直接不干活，那比"显示成
    brushctl"糟得多。
    """
    aid = get_browser_account()
    if not aid:
        return None
    try:
        from ..pool.quota import pool
        row = next((a for a in pool.list(include_cookies=True) if a.get("id") == aid), None)
        if not row:
            return None
        cookies = {c["name"]: c["value"] for c in (row.get("cookies") or [])
                   if c.get("name")}
        if not cookies:
            return None
        from ..protocol.client import DxstClient
        resp = DxstClient(cookies=cookies).userinfo()
        data = getattr(resp, "data", None)
        if not isinstance(data, dict) or not data.get("uid"):
            return None
        return data
    except Exception:  # noqa: BLE001  身份只是展示层，绝不能因此让插件停摆
        return None


def _local_overrides() -> dict[str, Any]:
    """data/local_api.json 可覆盖任何本地假响应，不用改代码。"""
    try:
        root = Path(get_config().farm.profile_root).parent
        p = root / "local_api.json"
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        pass
    return {}


def local_response(path: str, method: str) -> dict[str, Any] | None:
    ov = _local_overrides()
    key = path.strip("/")
    if key in ov:
        return ov[key]

    if key == "dxapp/pc/config":
        return {"errNo": 0, "code": 0, "msg": "ok",
                "data": {**DEFAULT_CONFIG, **ov.get("config", {})}}
    if key == "dxapp/pc/userinfo":
        real = _real_userinfo()
        if real is not None:
            # 用号池里那个号的真身份（名字/uid/vip/energy 都是上游原话）。
            return {"errNo": 0, "code": 0, "msg": "ok", "data": real}
        return {"errNo": 0, "code": 0, "msg": "ok",
                "data": {**FAKE_USERINFO, **ov.get("userinfo", {})}}
    if key == "dxapp/pc/check":
        return {"errNo": 0, "code": 0, "msg": "ok", "data": {"pass": True}}
    if key == "dxapp/pc/checkupgrade":
        return {"errNo": 0, "code": 0, "msg": "ok",
                "data": {"needUpdate": False, "version": ""}}
    if key == "dxapp/pluginvip/pc/status":
        return {"errNo": 0, "code": 0, "msg": "ok",
                "data": {"isActive": True, "vipStatus": 1, "energy": 9999,
                         "expireTime": 4102415999, "isVip": True}}
    if key.startswith("dxapp/pc/activity/"):
        return {"errNo": 0, "code": 0, "msg": "ok", "data": {}}
    if key == "dxapp/pc/eventreport" or key == "api/log":
        return {"errNo": 0, "code": 0, "msg": "ok", "data": {}}
    return None


def debug_trace(path: str, request: Request) -> None:
    """把扩展发来的原始 path+query 记一行，用于对齐签名参数（排查 302 时加的）。

    默认**关闭**（`BRC_TRACE=1` 才开）：每个请求 append 一行、文件只涨不轮转，
    跑一周就是几 MB 垃圾；每条还带完整 query（含题干），本身也不该常开。
    开了之后按 8 MB 轮转，只留一份 .1 备份。
    """
    if os.environ.get("BRC_TRACE", "0") != "1":
        return
    try:
        root = Path(get_config().farm.profile_root).parent
        p = root / "proxy_raw.log"
        try:
            if p.exists() and p.stat().st_size > 8 * 1024 * 1024:
                p.replace(p.with_suffix(".log.1"))
        except OSError:
            pass
        with p.open("a", encoding="utf-8") as fh:
            fh.write(f"{request.method} {path}?{request.url.query}\n")
    except Exception:  # noqa: BLE001
        pass


@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"])
async def proxy(path: str, request: Request) -> Response:
    debug_trace(path, request)
    if _blocked(path):
        return Response(
            '{"errNo":-1,"msg":"this endpoint is not proxied"}',
            status_code=501, media_type="application/json")

    fake = local_response(path, request.method)
    if fake is not None:
        return Response(json.dumps(fake, ensure_ascii=False),
                        status_code=200, media_type="application/json")

    cfg = get_config()
    upstream = cfg.dxst.api_host.rstrip("/") + "/" + path
    body = await request.body()
    profile = request.headers.get("x-brc-profile", "-")

    passthrough = {k: v for k, v in request.headers.items() if k.lower() not in HOP_HEADERS}
    passthrough["x-brc-profile"] = profile

    tried: set[int] = set()
    last_text: str | None = None

    for _ in range(cfg.pool.max_rotate):
        try:
            lease = pool.acquire(exclude=tried)
        except NoAvailableAccount:
            return Response(
                '{"errNo":-2,"msg":"account pool exhausted"}',
                status_code=503, media_type="application/json")
        tried.add(lease.account_id)

        headers = dict(passthrough)
        headers["cookie"] = _cookie_header(lease.cookies)

        try:
            cli = _async_client
            if cli is None or cli.is_closed:
                raise RuntimeError("gateway HTTP client is not initialized")
            r = await cli.request(
                request.method, upstream,
                params=request.query_params.multi_items(), content=body,
                headers=headers, timeout=httpx.Timeout(60.0))
        except httpx.HTTPError as exc:
            pool.release(lease, -1)
            return Response(f'{{"errNo":-3,"msg":"upstream {exc}"}}',
                            status_code=502, media_type="application/json")

        text = r.text
        last_text = text

        # 额度/风控/登录态判定：命中就记状态并换号重放。
        errno = _errno_of(r.status_code, r.content)

        pool.release(lease, errno)       # 唯一一次归还，errno 决定冷却策略

        if r.status_code == 200 and errno in (ERRNO_QUOTA, ERRNO_RISK, *ERRNO_NOT_LOGIN):
            continue
        return Response(text, status_code=r.status_code,
                        media_type=r.headers.get("content-type", "application/json"))

    return Response(last_text or '{"errNo":-4,"msg":"rotate exhausted"}',
                    status_code=502, media_type="application/json")