"""给学习者开一个「看得见」的浏览器窗口，人工查看进度/页面。

和两个东西分开：

- 刷课槽位 `BrowserSlot(0..n)` 是 headless、由调度器独占；这里另开一套
  profile（`data/profiles/browse-{learner_id}`）+ 可见窗口，互不干扰。
- 登录向导 `brushctl/api/login.py` 是「等登录态出现」；这里不抓 Cookie，
  只把库里已有的 Cookie 播进去，然后让用户自己点。

同一学习通账号两处同时在线会把课程页顶回 `i.mooc.chaoxing.com/space/index`
（刷课日志里表现为 `video frame disappeared`），所以该学习者有任务在跑时
默认拒绝，要强制才开。
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

from ..config import get_config
from ..db import db, uj
from ..farm.browser import (CHROMIUM_CHANNEL, ROOT_DOMAINS, _cookie_domain,
                            extension_args, merge_chromium_args)
from ..farm.chaoxing import COURSE_LIST_URL

HOME = {
    # 直接打开新版「总课程」页：每张课程卡自带任务点进度，不用再点「体验新版」。
    "chaoxing": COURSE_LIST_URL,
    "zhihuishu": "https://www.zhihuishu.com/studentHome",
    "welearn": "https://welearn.sflep.com/user.aspx",
    "ouchn": "https://lms.ouchn.cn/",
}

# 「打开浏览器」只允许停留在平台域名内（含搜题酱），防止误点外链跑到别的站。
ALLOWED_DOMAINS = tuple(ROOT_DOMAINS)


def _host_allowed(host: str) -> bool:
    host = (host or "").lower()
    return any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS)


def can_show_window() -> bool:
    """有没有能弹窗的显示环境（容器里通常没有）。"""
    import os
    if os.environ.get("BRC_LOGIN_HEADLESS") == "1":
        return False
    return os.name == "nt" or bool(os.environ.get("DISPLAY"))


class BrowseSession:
    def __init__(self, sid: str, learner_id: int, label: str, platform: str, url: str) -> None:
        self.sid = sid
        self.learner_id = learner_id
        self.label = label
        self.platform = platform
        self.url = url
        self.status = "starting"
        self.message = "正在启动浏览器"
        self.started_at = time.time()
        self.action = time.monotonic()
        self._ctx: Any = None
        self.last_digest: bytes | None = None   # 上一帧截图的 md5，用来跳过长传重复画面

    def public(self) -> dict[str, Any]:
        return {
            "sid": self.sid,
            "learner_id": self.learner_id,
            "label": self.label,
            "platform": self.platform,
            "url": self.url,
            "status": self.status,
            "message": self.message,
            "started_at": self.started_at,
        }


class BrowseManager:
    def __init__(self) -> None:
        self.sessions: dict[str, BrowseSession] = {}
        self._sessions_lock = threading.RLock()
        self._closed = False
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()
        self._pw: Any = None

    # ------------------------------------------------------------ 内部
    def _submit(self, coro) -> Any:
        if self._closed or self.loop.is_closed():
            coro.close()
            raise RuntimeError("browse manager is shut down")
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    async def _ensure_pw(self):
        if self._pw is None:
            from playwright.async_api import async_playwright
            self._pw = await async_playwright().start()
        return self._pw

    def profile_usage(self) -> dict[str, str]:
        """正在开着的浏览窗口占着哪些档案目录（面板据此拒绝清理）。"""
        out: dict[str, str] = {}
        with self._sessions_lock:
            for s in self.sessions.values():
                if s._ctx is None:
                    continue
                out[f"browse-{s.learner_id}"] = f"浏览窗口 {s.label}"
        return out

    def shutdown(self) -> None:
        """关掉所有可见窗口并停掉这条 playwright 连接。

        `self._pw` 必须显式停：不自停的话每开一次可视化窗口都会留下一个
        playwright driver 子进程，主进程退出时全靠操作系统回收。服务端
        shutdown / lifespan 结束时调这里。

        这个方法从**主线程**调用（lifespan 里），所以只往自建 loop 里投递协程，
        不直接 await。
        """
        async def _stop():
            with self._sessions_lock:
                sessions = list(self.sessions.values())
                self.sessions.clear()
            ctxs = [s._ctx for s in sessions if s._ctx is not None]
            for ctx in ctxs:
                try:
                    await ctx.close()
                except Exception as exc:  # noqa: BLE001
                    print(f"[browse] context close failed: {exc}")
            if self._pw is not None:
                try:
                    await self._pw.stop()
                except Exception as exc:  # noqa: BLE001
                    print(f"[browse] playwright stop failed: {exc}")
                self._pw = None

        if self._closed:
            return
        try:
            self._submit(_stop()).result(timeout=20)
        except Exception as exc:  # noqa: BLE001 退出路径，尽力而为
            print(f"[browse] shutdown failed: {exc}")
        finally:
            self._closed = True
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
        except Exception:  # noqa: BLE001
            pass
        # 线程退出之后才关 loop：在跑着的 loop 上 close() 会报
        # "Cannot close a running event loop"，而且每漏一次就漏一个
        # ProactorEventLoop（Windows 上还挂着 IOCP 句柄）。
        self._thread.join(timeout=20)
        if not self._thread.is_alive():
            try:
                self.loop.close()
            except Exception as exc:  # noqa: BLE001
                print(f"[browse] event loop close failed: {exc}")

    def _profile_dir(self, learner_id: int) -> Path:
        root = Path(get_config().farm.profile_root)
        root.mkdir(parents=True, exist_ok=True)
        return root / f"browse-{learner_id}"

    async def _seed_pool_cookies(self, ctx: Any) -> str:
        """把「选中的号池账号」的 Cookie 写进这个可见窗口。

        为什么需要：号池里的号平时只作为**接口凭证**（`/dxai/**` 借号时由网关
        覆盖 Cookie），浏览器里从来没有它们的登录态。所以用户在窗口里点插件、
        或者自己打开 `daxuesoutijiang.com`，看到的都是未登录。

        这里把 `DXUSS` 等 Cookie 按号池记录的域写到浏览器里，让窗口里的插件
        走「自己的 Cookie」这条路：`/dxapp/pc/userinfo` 打到本机 `/dxst` 网关时
        带的就是这个号，插件面板显示的就是这个号的真身份。

        返回被写入的账号标签；没选中/没有号时返回空串。
        """
        try:
            from ..gateway.dxst_proxy import get_browser_account
            from ..pool.quota import pool

            aid = get_browser_account()
            if not aid:
                return ""
            row = next((a for a in pool.list(include_cookies=True)
                        if a.get("id") == aid), None)
            if not row:
                return ""
            pairs = [c for c in (row.get("cookies") or []) if c.get("name")]
            if not pairs:
                return ""
            jar = []
            for c in pairs:
                name, value = str(c["name"]), str(c.get("value") or "")
                if not value:
                    continue
                # 搜题酱所有接口都在 .daxuesoutijiang.com 下（含 www / passport
                # / cdn-img 等子域），挂根域才能被插件发出去。
                jar.append({"name": name, "value": value,
                            "domain": ".daxuesoutijiang.com", "path": "/"})
            if not jar:
                return ""
            await ctx.add_cookies(jar)
            return str(row.get("label") or f"#{aid}")
        except Exception:  # noqa: BLE001  播 Cookie 失败不该拦住开窗口
            return ""

    async def _run(self, s: BrowseSession, cookies: list[Mapping[str, Any]]) -> None:
        ctx = None
        try:
            # 打开前先清掉这个 learner 的 profile 残留锁/孤儿进程，否则 chrome 会弹
            # "The profile appears to be in use by another Chromium process"。
            from ..farm.browser import clean_profile_lock
            leftovers = clean_profile_lock(self._profile_dir(s.learner_id))
            if leftovers:
                print(f"[browse] 清理残留: {leftovers}")
            pw = await self._ensure_pw()
            ext_args = extension_args()
            kwargs: dict[str, Any] = dict(
                user_data_dir=str(self._profile_dir(s.learner_id)),
                headless=True,
                viewport={'width': 1200, 'height': 780},
                accept_downloads=False,
                locale=get_config().farm.locale,
                timezone_id=get_config().farm.timezone,
                args=merge_chromium_args(
                    ["--no-first-run", "--no-default-browser-check",
                     "--disable-blink-features=AutomationControlled",
                     # 容器里 /dev/shm 可能只有 64MB，Chromium 拿它做渲染缓冲
                     "--disable-dev-shm-usage"],
                    # 把「大学搜题酱」插件装上：用户开这个窗口就是为了人工看进度、
                    # 顺手用插件解题。扩展目录从 config.farm.extension_dir 来，
                    # 和刷课槽位是同一份（已打补丁的那份）。
                    ext_args,
                ),
            )
            if ext_args:
                # 只有要装扩展时才要求完整 Chromium 构建。
                # 默认的 `chromium_headless_shell` 没有扩展子系统，
                # `--load-extension` 会被静默忽略（详见 browser.CHROMIUM_CHANNEL）。
                kwargs["channel"] = CHROMIUM_CHANNEL
            ctx = await pw.chromium.launch_persistent_context(**kwargs)
            if s.status == 'closed':
                return
            s._ctx = ctx
            await ctx.clear_cookies()
            await ctx.clear_permissions()
            # 播种库里那份 Cookie：域名缺失的按根域兜底，否则跳到课程页就是未登录
            host = (s.url.split("//", 1)[-1].split("/", 1)[0] if "//" in s.url else None)
            default_domain = _cookie_domain(host)
            good = []
            for c in cookies or []:
                item = dict(c) if isinstance(c, Mapping) else {}
                if not item.get("name"):
                    continue
                domain = item.get("domain") or item.get("url") or default_domain
                if not domain:
                    continue
                item.pop("url", None)
                item["domain"] = domain if domain.startswith(".") else "." + domain.lstrip(".")
                item["path"] = item.get("path") or "/"
                if not item.get("expires") or item["expires"] < 0:
                    item.pop("expires", None)
                item.pop("sameSite", None)
                good.append(item)
            if good:
                try:
                    await ctx.add_cookies(good)
                except Exception as exc:  # noqa: BLE001
                    s.message = f"Cookie 播种部分失败：{exc}"
            # 把号池里选中的那个搜题酱号也播进去：这样用户在窗口里直接打开
            # `daxuesoutijiang.com` 就是已登录状态（不是只靠本地假接口"看起来已登录"）。
            seeded = await self._seed_pool_cookies(ctx)
            if seeded:
                s.message = f"已载入搜题酱账号：{seeded}"
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            with self._sessions_lock:
                s.message = "正在加载全部课程…"
            await page.goto(s.url, wait_until="domcontentloaded", timeout=60_000)
            # 扩展首次启动可能另开欢迎页，不能让它覆盖全部课程。
            for other in ctx.pages:
                if other != page:
                    try:
                        await other.close()
                    except Exception:  # noqa: BLE001
                        pass
            await page.bring_to_front()
            if s.status == 'closed':
                return
            # 先把状态字段准备好再切 open，避免 screen() 恰好读到半初始化状态。
            s.guard = asyncio.Lock()
            s.touch = time.monotonic()
            s.message = ('已载入搜题酱账号：' + seeded if seeded else '浏览器已打开')
            s.status = 'open'
            while s.status == 'open':
                await asyncio.sleep(3)
                if s.status != "open":
                    return
                if time.monotonic() - s.touch > 100 or time.monotonic() - s.action > 900:
                    # 保留会话给前端读一次具体原因（下次 open 时再清理）
                    s.status = 'closed'
                    s.message = '长时间无操作，窗口已自动关闭'
                    return
                if not ctx.pages:
                    s.status = 'closed'
                    s.message = '页面已关闭，窗口已关闭'
                    return
        except asyncio.CancelledError:
            with self._sessions_lock:
                s.status, s.message = "closed", "浏览任务已取消"
            raise
        except Exception as exc:  # noqa: BLE001
            with self._sessions_lock:
                s.status = "error"
                s.message = f"{type(exc).__name__}: {exc}"
        finally:
            if s.status != "open" and ctx is not None:
                with self._sessions_lock:
                    if s._ctx is ctx:
                        s._ctx = None
                try:
                    await ctx.close()
                except Exception as exc:  # noqa: BLE001
                    print(f"[browse] context close failed ({s.sid}): {exc}")

    # ------------------------------------------------------------ 对外
    def screen(self, sid, command):
        import base64
        from urllib.parse import urlsplit
        with self._sessions_lock:
            s = self.sessions.get(sid)
            if not s:
                return {'status': 'closed', 'message': '窗口已关闭或不存在，请重新打开'}
            if s.status == 'error':
                return {'status': 'closed',
                        'message': s.message or '窗口启动失败，请重新打开'}
            if s.status == 'closed':
                return {'status': 'closed',
                        'message': s.message or '窗口已关闭或启动失败，请重新打开'}
            if s.status != 'open':
                return {'status': 'starting', 'message': s.message or '正在启动浏览器'}

        async def draw():
            async with s.guard:
                s.touch = time.monotonic()
                pages = s._ctx.pages if s._ctx is not None else []
                if not pages:
                    return {'status': 'closed', 'message': '页面已关闭，窗口已关闭'}
                page = pages[-1]
                op = command.get('op', 'frame')
                if op != 'frame':
                    s.action = s.touch
                if op == 'home':
                    for child in pages[1:]:
                        try:
                            await child.close()
                        except Exception:  # noqa: BLE001
                            pass
                    page = pages[0]
                    try:
                        await page.goto(s.url, wait_until='commit', timeout=7000)
                    except Exception:  # noqa: BLE001 跳转慢也在加载中，下面照常截图
                        pass
                elif op == 'back':
                    if len(pages) > 1:
                        try:
                            await page.close()
                        except Exception:  # noqa: BLE001
                            pass
                        page = pages[-2]
                    else:
                        try:
                            await page.go_back(wait_until='commit', timeout=7000)
                        except Exception:  # noqa: BLE001
                            pass
                host = urlsplit(page.url).hostname or ''
                if not _host_allowed(host):
                    return {'status': 'blocked', 'message': '请返回全部课程'}
                if op in ('click', 'scroll', 'move'):
                    x = max(0, min(1199, int(command.get('x', 0))))
                    y = max(0, min(779, int(command.get('y', 0))))
                    await page.mouse.move(x, y)
                    if op == 'click':
                        await page.mouse.click(x, y)
                    if op == 'scroll':
                        await page.mouse.wheel(0, max(-1200, min(1200, int(command.get('dy', 0)))))
                elif op == 'text':
                    await page.keyboard.insert_text(str(command.get('text', ''))[:500])
                elif op == 'key' and command.get('key') in ('Enter', 'Backspace', 'Tab', 'Escape'):
                    await page.keyboard.press(command['key'])
                image = await page.screenshot(type='jpeg', quality=64, timeout=4500)
                digest = hashlib.md5(image).digest()
                if digest == s.last_digest:
                    # 画面没变：不重复传 base64，前端继续显示上一帧即可
                    return {'status': 'open', 'message': s.message, 'unchanged': True}
                s.last_digest = digest
                return {'status': 'open', 'message': s.message,
                        'image': base64.b64encode(image).decode()}

        future = self._submit(draw())
        try:
            return future.result(timeout=13)
        except Exception:
            future.cancel()
            return {'status': 'retry', 'message': '页面加载中…'}

    def busy_task(self, learner_id: int) -> dict[str, Any] | None:
        row = db().one(
            "SELECT id, state FROM task WHERE learner_id=? AND state IN ('queued','running') "
            "ORDER BY CASE state WHEN 'running' THEN 0 ELSE 1 END LIMIT 1",
            (learner_id,),
        )
        return dict(row) if row else None

    def open(self, learner_id: int, url: str | None = None,
             force: bool = False) -> dict[str, Any]:
        lr = db().one("SELECT id,label,platform,cookies FROM learner WHERE id=?", (learner_id,))
        if not lr:
            raise KeyError("学习者不存在")
        busy = self.busy_task(learner_id)
        if busy and not force:
            return {"ok": False, "reason": "learner_busy", "task": busy,
                    "message": (f"这个学习者还有任务 #{busy['id']} 在{'跑' if busy['state'] == 'running' else '排队'}，"
                                "同一账号两处登录会把刷课页面顶回首页。要强行查看请点「强制打开」。")}
        platform = (lr["platform"] or "chaoxing").lower()
        target = url or HOME.get(platform) or HOME["chaoxing"]
        sid = uuid.uuid4().hex
        s = BrowseSession(sid, learner_id, lr["label"], platform, target)
        with self._sessions_lock:
            # 清掉已经结束的旧会话，避免 sessions 字典无限累积
            for old_sid, old in list(self.sessions.items()):
                if old.status in ('error', 'closed') and old._ctx is None:
                    self.sessions.pop(old_sid, None)
            if any(x.status in ('starting', 'open') for x in self.sessions.values()):
                return {'ok': False, 'message': '已有浏览器窗口，请先关闭或等待空闲回收'}
            self.sessions[sid] = s
        cookies = uj(lr["cookies"], [])
        try:
            self._submit(self._run(s, cookies))
        except Exception:
            with self._sessions_lock:
                self.sessions.pop(sid, None)
            raise
        with self._sessions_lock:
            out = s.public()
        out["ok"] = True
        return out

    def get(self, sid: str) -> dict[str, Any]:
        with self._sessions_lock:
            s = self.sessions.get(sid)
            if not s:
                raise KeyError(sid)
            return s.public()

    def close(self, sid: str) -> dict[str, Any]:
        with self._sessions_lock:
            s = self.sessions.pop(sid, None)
        if not s:
            return {"ok": True, "status": "closed"}

        async def shut():
            ctx, s._ctx = s._ctx, None
            try:
                if ctx is not None:
                    await ctx.close()
            except Exception as exc:  # noqa: BLE001
                print(f"[browse] context close failed ({sid}): {exc}")
            with self._sessions_lock:
                s.status = "closed"
                s.message = "窗口已关闭"

        with self._sessions_lock:
            s.status = "closed"
            s.message = "窗口已关闭"
        try:
            self._submit(shut()).result(timeout=30)
        except Exception as exc:  # noqa: BLE001
            print(f"[browse] close failed ({sid}): {exc}")
        return {"ok": True, "status": "closed"}

    def list(self) -> list[dict[str, Any]]:
        with self._sessions_lock:
            return [s.public() for s in list(self.sessions.values())]

    def inspect(self, sid: str) -> dict[str, Any]:
        """在窗口自己的事件循环里读一次它当前的真实状态。

        为什么放在这里而不是测试脚本里：`_ctx` 是 **browse 自己的 loop** 里
        创建的对象，从外部 loop 调 `new_cdp_session` 会直接报
        "attached to a different loop"。所以只能把探针投递进那个 loop。
        """
        with self._sessions_lock:
            s = self.sessions.get(sid)
        if s is None:
            return {"ok": False, "err": "no such session"}

        async def _probe() -> dict[str, Any]:
            ctx = s._ctx
            if ctx is None:
                return {"ok": False, "err": "context gone"}
            out: dict[str, Any] = {"ok": True, "url": s.url, "status": s.status}
            # 1) 这个窗口里到底带了哪些 daxuesoutijiang 的 cookie
            try:
                jar = await asyncio.wait_for(
                    ctx.cookies("https://www.daxuesoutijiang.com"), timeout=15)
                out["cookies"] = sorted(
                    f"{c.get('name')}@{(c.get('domain') or '')}" for c in jar
                    if "daxuesouti" in (c.get("domain") or ""))
            except Exception as exc:  # noqa: BLE001
                out["cookies_err"] = f"{type(exc).__name__}: {exc}"[:120]
            # 2) 插件有没有被这个窗口加载（CDP target 里看扩展 service worker）
            try:
                page = ctx.pages[0] if ctx.pages else await asyncio.wait_for(
                    ctx.new_page(), timeout=15)
                cdp = await asyncio.wait_for(ctx.new_cdp_session(page), timeout=15)
                t = await asyncio.wait_for(cdp.send("Target.getTargets"), timeout=15)
                out["extension_targets"] = [x.get("url") for x in (t.get("targetInfos") or [])
                                            if "chrome-extension://" in (x.get("url") or "")]
            except Exception as exc:  # noqa: BLE001
                out["extension_err"] = f"{type(exc).__name__}: {exc}"[:120]
            # 3) 重播一次号池 cookie 并立刻回读 —— 用来定位「播种到底成没成」。
            #    原来的写法只写不读，播种失败会静默；这次把两边都记下来。
            try:
                label = await self._seed_pool_cookies(ctx)
                out["seeded"] = label
                jar2 = await asyncio.wait_for(
                    ctx.cookies("https://www.daxuesoutijiang.com"), timeout=15)
                out["cookies_after_seed"] = sorted(
                    f"{c.get('name')}@{(c.get('domain') or '')}" for c in jar2
                    if "daxuesouti" in (c.get("domain") or ""))
            except Exception as exc:  # noqa: BLE001
                out["seed_err"] = f"{type(exc).__name__}: {exc}"[:160]
            # 注意：不要再从这里 fetch 本机 /dxst。窗口是 https 页面，
            # 打到 http://127.0.0.1 属于混合内容，Chromium 会直接拦掉并且
            # evaluate 一直挂着（实测 60 秒超时）。身份要验就直接查 HTTP 接口。
            return out

        try:
            return self._submit(_probe()).result(timeout=45)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "err": f"{type(exc).__name__}: {exc}"[:200]}


browse_manager = BrowseManager()