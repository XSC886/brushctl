"""登录抓取：把 Cookie 拿到手，交给号池或学习者库。

两条通道，按平台的 `mode` 字段分流：

* `qr`（搜题酱）：后台 headless 打开站点，把登录二维码从 canvas 里取出来交给
  面板显示，用户用手机 App 扫一下就完成登录，**全程不弹浏览器窗口**。
  登录态一到手就自动入库，用户不需要点任何按钮。
* `window`（超星/智慧树/Welearn/国开）：这些平台没有扫码通道，仍然开一个真实
  窗口让人自己登录，识别到 Cookie 后由面板点「保存」入库。

为什么不用「读用户自己浏览器的 Cookie」：Edge 158 对 Cookies 库加独占锁，
Cookie 还是 v20 app-bound 加密，且 Edge 136+ 拒绝在默认 profile 上开 CDP。
所以只能由本工具自己的浏览器完成一次登录。
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import get_config
from ..pool.quota import pool


def can_show_window() -> bool:
    """当前环境能不能起一个有画面的浏览器窗口。

    `window` 通道必须 headless=False（要人看着屏幕操作），所以容器里、纯 SSH
    的服务器上它天然做不了事。判断依据就三条：Windows/macOS 一定有；Linux 看
    DISPLAY；显式给了 BRC_LOGIN_HEADLESS=1 就当没屏。
    """
    if os.name == "nt" or sys.platform == "darwin":
        return True
    if os.environ.get("BRC_LOGIN_HEADLESS") == "1":
        return False
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


# ---------------------------------------------------------------- 扫码通道细节
# 搜题酱首页右上角那个「登录」按钮：点了才会渲染登录弹窗（含二维码 canvas）。
DX_OPEN_LOGIN_JS = ("()=>{const b=document.querySelector('button.login-btn');"
                    "if(!b)return false;b.click();return true;}")
# 二维码是 140x140 的 canvas，直接 toDataURL 就是原生分辨率，不用再缩放重采样。
DX_QR_CANVAS_JS = """()=>{
  const c = document.querySelector('.login-by-qrcode-wrapper canvas');
  if (!c) return '';
  try { return c.toDataURL('image/png'); } catch (e) { return ''; }
}"""
# 二维码过期后站点会盖一层「点击刷新」，点整个扫码区即可重新出码。
DX_QR_REFRESH_JS = ("()=>{const c=document.querySelector('.login-by-qrcode-content');"
                    "if(c){c.click();return true;}return false;}")

# ---------------------------------------------------------------- 学习通扫码
# 2026-12-11 实测 passport2.chaoxing.com/login：
#
#   * 扫码面板**默认就在**，不用点任何按钮（页面右侧直接是二维码）
#   * 二维码是 `<img src="/createqr?uuid=<UUID>&fid=-1">`，180×180，**不是 canvas**
#   * 页面自己每 3 秒 POST `/getauthstatus/v2`
#         body: enc=<ENC>&uuid=<UUID>&doubleFactorLogin=0&forbidotherlogin=0
#         未登录响应: {"mes":"未登录","type":"3","status":false}
#         扫码并确认后 status 变 true，页面自动跳转、Cookie 落地
#
# 所以这里只要能「把 img 转成 dataURL」就够了 —— 用 canvas 画一遍再导出。
# 学习通和 createqr 同源（都在 chaoxing.com），drawImage 不会污染画布，
# 因此 toDataURL 可用（跨域图会抛 SecurityError）。
CX_QR_IMG_JS = """()=>{
  const img = [...document.querySelectorAll('img')]
      .find(i => (i.src || '').includes('createqr'));
  if (!img || !img.naturalWidth) return '';
  try {
    const c = document.createElement('canvas');
    c.width = img.naturalWidth;
    c.height = img.naturalHeight;
    c.getContext('2d').drawImage(img, 0, 0);
    return c.toDataURL('image/png');
  } catch (e) { return ''; }
}"""

# 各平台的「取二维码」脚本。`dx` 是 canvas 直出，`chaoxing` 是 img 转 canvas。
QR_READERS = {
    "dx": DX_QR_CANVAS_JS,
    "chaoxing": CX_QR_IMG_JS,
}

# 各平台「怎么让二维码出现」。不在表里的 = 打开页面就有码，不需要点。
QR_OPENERS = {
    "dx": DX_OPEN_LOGIN_JS,
}

# ---------------------------------------------------------------- 账号密码登录
# 学习通 passport2 的密码表单（2026-12-11 实测字段）：
#
#   可见：  #phone  (text, placeholder「手机号/超星号」)
#           #pwd    (password)
#           #loginBtn  onclick="loginByPhoneAndPwd()"
#   隐藏：  #fid / #refer / #t / #uuid / #enc / #validate
#           #forbidotherlogin / #doubleFactorLogin
#
# 提交前页面会自己把手机号和密码 AES 加密（CBC + Pkcs7，key=transferKey），
# 然后 POST `/fanyalogin`。所以**不能直接调接口** —— 密钥和加密都在页面里，
# 必须用页面自己的 `loginByPhoneAndPwd()`。
#
# 判定成功仍然只看 Cookie 里有没有 `_uid`（和扫码通道同一个 marker），
# 不看页面提示文案 —— 文案会随活动改，Cookie 不会。
CX_FILL_PWD_JS = """(arg) => {
  const ph = document.querySelector('#phone');
  const pw = document.querySelector('#pwd');
  const btn = document.querySelector('#loginBtn');
  if (!ph || !pw) return {ok: false, why: '表单没找到'};
  // 用原生 setter 赋值：直接 el.value= 在某些框架下不触发校验
  const setVal = (el, v) => {
    const d = Object.getOwnPropertyDescriptor(
      el.constructor.prototype, 'value');
    if (d && d.set) d.set.call(el, v); else el.value = v;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  };
  setVal(ph, arg.account);
  setVal(pw, arg.password);
  if (!btn) return {ok: false, why: '登录按钮没找到'};
  btn.click();
  return {ok: true};
}"""

# 点完按钮后，页面可能弹图形验证码 / 短信验证，读一下有没有挡住
CX_PWD_BLOCKER_JS = """() => {
  const vis = e => { if (!e) return false;
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0; };
  // 图形验证码输入框（#validate 是隐藏域，可见的那个是别的 id）
  const codeInput = [...document.querySelectorAll('input')]
    .find(e => vis(e) && /code|validate|verify/i.test(e.id + e.name + e.placeholder));
  const errText = [...document.querySelectorAll('.err-txt, #err-txt, .tooltip, .ant-message')]
    .filter(vis).map(e => (e.innerText || '').trim()).filter(Boolean).join(' | ');
  return {
    need_code: !!codeInput,
    code_field: codeInput ? codeInput.id || codeInput.name : '',
    captcha_img: !!document.querySelector('img[src*=captcha], img[src*=validate], #captchaImg'),
    error_text: errText.slice(0, 160),
  };
}"""


PLATFORMS: dict[str, dict[str, Any]] = {
    "dx": {
        "name": "搜题酱",
        "url": "https://www.daxuesoutijiang.com/upload-question",
        "domains": ["daxuesoutijiang.com"],
        "marker": "DXUSS",
        "target": "pool",
        "mode": "qr",
        "qr_tip": "用「大学搜题酱」App 在「我的」页点「电脑端扫码」",
    },
    "chaoxing": {
        "name": "超星/学习通",
        "url": "https://passport2.chaoxing.com/login?refer=http://i.chaoxing.com",
        "domains": ["chaoxing.com", "xuexitong.com"],
        "marker": "_uid",
        "target": "learner",
        # 2026-12-11 改成扫码：passport2 登录页右侧默认就是「使用学习通APP扫码登录」，
        # 二维码是 `<img src="/createqr?uuid=…&fid=-1">`，页面自己每 3 秒
        # POST `/getauthstatus/v2` 轮询，`status:true` 即已确认。
        # 这样容器里（没有显示器）也能加学习通账号 —— 原来 `window` 通道
        # 必须有桌面，NAS 上根本用不了。
        "mode": "qr",
        # 文案按平台分开 —— 原来这里写死「大学搜题酱」，学习通也显示那句，
        # 用户会以为扫错 App。
        "qr_tip": "打开「学习通」App → 右上角「扫一扫」→ 确认登录",
        # 学习通同时支持账号密码（passport2 的表单），容器里没手机也能加号
        "password_login": True,
    },
    "zhihuishu": {
        "name": "智慧树",
        "url": "https://passport.zhihuishu.com/login",
        "domains": ["zhihuishu.com"],
        "marker": "CASLOGC",
        "target": "learner",
        "mode": "window",
    },
    "welearn": {
        "name": "Welearn",
        "url": "https://welearn.sflep.com/user.aspx",
        "domains": ["sflep.com"],
        "marker": "ASP.NET_SessionId",
        "target": "learner",
        "mode": "window",
    },
    "ouchn": {
        "name": "国开学习网",
        "url": "https://lms.ouchn.cn/user/login",
        "domains": ["ouchn.cn"],
        "marker": "session",
        "target": "learner",
        "mode": "window",
    },
}


# ---------------------------------------------------------------- 档案目录清理
def _proc_image(pid: int) -> str:
    """进程的可执行文件全路径（拿不到就返回空串）。"""
    if os.name != "nt" or not pid:
        return ""
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = k32.OpenProcess(0x1000, False, pid)
    if not handle:
        return ""
    try:
        size = ctypes.c_ulong(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if not k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        return buf.value
    finally:
        k32.CloseHandle(handle)


def _kill_tree(pid: int) -> bool:
    """连同子进程一起收掉（用来清理上次残留、仍占着档案的浏览器）。"""
    if os.name != "nt":
        try:
            os.kill(pid, 15)
            return True
        except OSError:
            return False
    try:
        done = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                              capture_output=True, timeout=20)
        return done.returncode == 0
    except Exception as exc:  # noqa: BLE001
        print(f"[login] taskkill {pid} failed: {exc}")
        return False


def _is_our_chromium(path: str) -> bool:
    """确认那个 pid 是我们自己打包的 chromium，别误杀别的进程。"""
    low = (path or "").replace("\\", "/").lower()
    return low.endswith("/chrome.exe") and "playwright-browsers" in low


def _profile_holders(profile: Path) -> list[int]:
    """找出命令行里带着这个 profile 目录的 chromium 进程。

    为什么需要它：Chromium 对同一 `--user-data-dir` 有 ProcessSingleton 机制。
    第二个实例发现目录已被占用时不会报错，而是把整条命令行转发给已有实例然后
    自己退出；已有窗口被顶到前台并多出一个空白标签。Playwright 那边只看到
    `TargetClosedError`，而用户眼前那张登录页已经退到后台——表现就是「输入框
    点得动，但一个字也打不进去」。所以开新会话前先把占着目录的孤儿清掉。
    """
    if os.name != "nt":
        return []
    target = str(profile).replace("'", "''")
    ps = (
        "$p = Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
        "Where-Object { $_.CommandLine -and "
        f"$_.CommandLine.ToLower().Contains('{target.lower()}') }}; "
        "if ($p) { $p | ForEach-Object { $_.ProcessId } }"
    )
    try:
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, timeout=25, text=True,
            encoding="utf-8", errors="replace",
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[login] scan profile holders failed: {exc}")
        return []
    out: list[int] = []
    for line in (done.stdout or "").splitlines():
        line = line.strip()
        if line.isdigit():
            out.append(int(line))
    return out


def _evict_profile_holders(profile: Path) -> list[int]:
    """把占着档案目录的孤儿浏览器收掉，返回被清掉的 pid。"""
    killed: list[int] = []
    for pid in _profile_holders(profile):
        if pid == os.getpid():
            continue
        if not _is_our_chromium(_proc_image(pid)):
            continue
        if _kill_tree(pid):
            killed.append(pid)
    if killed:
        print(f"[login] 清掉占着档案的残留浏览器：{killed}")
        time.sleep(0.4)
    return killed


@dataclass
class Session:
    sid: str
    platform: str
    label: str
    status: str = "starting"       # starting | qr | waiting | captured | error | closed
    message: str = ""
    cookies: list[dict[str, Any]] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    qr: str = ""                   # data:image/png;base64,... 只在 mode=qr 时有值
    qr_at: float = 0.0             # 二维码版本号（时间戳），面板据此决定要不要重新取图
    added: int = 0                 # 自动入库后的记录 id（0 表示还没入库）
    # 账号密码登录用。只活在内存里，绝不落盘、不写日志、不进 public()。
    account: str = ""
    password: str = ""
    _ctx: Any = None

    def public(self) -> dict[str, Any]:
        spec = PLATFORMS.get(self.platform, {})
        names = {c["name"] for c in self.cookies}
        return {
            "sid": self.sid, "platform": self.platform, "label": self.label,
            "status": self.status, "message": self.message,
            "alive_seconds": int(time.time() - self.started_at),
            "cookie_count": len(self.cookies),
            "cookie_names": sorted(names)[:30],
            "marker": spec.get("marker", ""),
            "has_marker": spec.get("marker", "") in names,
            "mode": spec.get("mode", "window"),
            "qr_at": self.qr_at,
            "added": self.added,
        }


class LoginManager:
    """所有浏览器操作都在一个专属事件循环线程里跑，HTTP 侧只投递协程。"""

    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self._sessions_lock = threading.RLock()
        # 正在拉起窗口的 sid，按 profile 名索引：双击「开始登录」时第二次直接
        # 复用第一个会话，别再对同一个目录发一次 launch。
        self._pending: dict[str, str] = {}
        # sid → 仍在轮询的任务本体。停服务时要按任务取消：run_coroutine_threadsafe
        # 返回的 concurrent Future 一旦开跑就 cancel() 不动，loop 一停会报
        # "Task was destroyed but it is pending!"。
        self._runs: dict[str, Any] = {}
        self._closed = False
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()
        self._pw: Any = None

    # ------------------------------------------------------------ 内部
    def _submit(self, coro) -> Any:
        if self._closed or self.loop.is_closed():
            coro.close()
            raise RuntimeError("login manager is shut down")
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def shutdown(self, timeout: float = 20.0) -> None:
        """关掉所有浏览器上下文，再停掉这条专属 loop。"""
        if self._closed:
            return

        async def _stop() -> None:
            with self._sessions_lock:
                sessions = list(self.sessions.values())
                self.sessions.clear()
                runs = list(self._runs.values())
                self._runs.clear()
            # 只取消我们自己那几条任务。不能对 asyncio.all_tasks() 一刀切：
            # Playwright 的 CDP 读写也在同一 loop 上，取消它们会在停 loop 时
            # 抛 "I/O operation on closed pipe"。
            for task in runs:
                if not task.done():
                    task.cancel()
            if runs:
                await asyncio.gather(*runs, return_exceptions=True)
            for session in sessions:
                ctx, session._ctx = session._ctx, None
                if ctx is not None:
                    try:
                        await ctx.close()
                    except Exception as exc:  # noqa: BLE001
                        print(f"[login] context close failed ({session.sid}): {exc}")
                session.status, session.message = "closed", "服务关闭"
            if self._pw is not None:
                try:
                    await self._pw.stop()
                except Exception as exc:  # noqa: BLE001
                    print(f"[login] playwright stop failed: {exc}")
                self._pw = None

        try:
            self._submit(_stop()).result(timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            print(f"[login] shutdown failed: {exc}")
        finally:
            self._closed = True
            try:
                self.loop.call_soon_threadsafe(self.loop.stop)
            except Exception as exc:  # noqa: BLE001
                print(f"[login] event loop stop failed: {exc}")
            # 线程退出之后才关 loop，否则报 "Cannot close a running event loop"，
            # 而且每建一次 LoginManager（测试里很频繁）就漏一个 ProactorEventLoop。
            self._thread.join(timeout=timeout)
            if not self._thread.is_alive():
                try:
                    self.loop.close()
                except Exception as exc:  # noqa: BLE001
                    print(f"[login] event loop close failed: {exc}")

    async def _ensure_pw(self):
        if self._pw is None:
            from playwright.async_api import async_playwright
            self._pw = await async_playwright().start()
        return self._pw

    def _profile_dir(self, platform: str, label: str) -> Path:
        """同一平台 + 同一账号名 → 同一 profile 目录，登录态可复用。"""
        root = Path(get_config().farm.profile_root).parent / "logins"
        root.mkdir(parents=True, exist_ok=True)
        return root / self._profile_name(platform, label)

    @staticmethod
    def _profile_name(platform: str, label: str) -> str:
        slug = "".join(c if (c.isalnum() or c in "-_") else "_" for c in label)[:40] or "acc"
        return f"{platform}-{slug}"

    def profile_usage(self) -> dict[str, str]:
        """正在开着的会话占着哪些档案目录（面板据此拒绝清理）。"""
        out: dict[str, str] = {}
        with self._sessions_lock:
            for s in self.sessions.values():
                if s._ctx is None:
                    continue
                out[self._profile_name(s.platform, s.label)] = f"登录窗口 {s.label}"
        return out

    # ------------------------------------------------------------ 扫码通道
    async def _read_qr(self, page, platform: str = "dx") -> str:
        """从页面取二维码 PNG（dataURL）。取不到返回空串。

        两个平台的二维码载体不同，所以脚本要分：
          * 搜题酱：`<canvas>` 直出（`toDataURL`）
          * 学习通：`<img src="/createqr?uuid=…">`，用 canvas 画一遍再导出
            （同源，不会污染画布）
        """
        js = QR_READERS.get(platform, DX_QR_CANVAS_JS)
        try:
            return await page.evaluate(js) or ""
        except Exception as exc:  # noqa: BLE001  弹窗重建时里面会短暂为空
            print(f"[login] 取二维码失败（{platform}）：{exc}")
            return ""

    async def _open_qr(self, page, url: str, platform: str = "dx") -> str:
        """打开站点 → （需要的话）点「登录」→ 等二维码出现，返回 dataURL。

        学习通打开页面就有码（`QR_OPENERS` 里没有它），所以「点」这一步跳过，
        直接进「取」的轮询。
        """
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        opener = QR_OPENERS.get(platform)
        if opener is None:
            # 打开就有码：直接等它画出来（img 的 naturalWidth 要等加载完）
            for _ in range(40):                    # 40 × 500ms = 20 秒
                qr = await self._read_qr(page, platform)
                if qr:
                    return qr
                await page.wait_for_timeout(500)
            raise RuntimeError(f"没等到登录二维码：{platform} 页面结构可能变了")
        # 首屏是 Nuxt 客户端渲染，按钮要等 JS 挂上去；点早了拿不到节点。
        # 点开弹窗后 canvas 还异步画一会儿，所以「点」和「取」要分开等。
        for _ in range(30):
            await page.wait_for_timeout(500)
            if await page.evaluate(opener):
                for _ in range(20):
                    qr = await self._read_qr(page, platform)
                    if qr:
                        return qr
                    await page.wait_for_timeout(500)
        raise RuntimeError("没等到登录二维码：页面结构可能变了")

    async def _run_qr(self, s: Session, url: str, ctx: Any, profile: Path,
                      note: str) -> None:
        """headless 扫码登录：出码 → 轮询 Cookie → 登录成功即入库。"""
        spec = PLATFORMS[s.platform]
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        qr = await self._open_qr(page, url, s.platform)
        with self._sessions_lock:
            s._ctx = ctx
            s.status = "qr"
            s.qr, s.qr_at = qr, time.time()
            s.message = f"用手机 App 扫码登录：{spec['name']}" + note
        for _ in range(150):                       # 150 × 2s = 5 分钟
            await asyncio.sleep(2)
            cookies = await ctx.cookies()
            names = {c["name"] for c in cookies}
            if spec["marker"] in names and any(
                    d in c["domain"] for c in cookies for d in spec["domains"]):
                mine = [c for c in cookies
                        if any(d in c["domain"] for d in spec["domains"])]
                with self._sessions_lock:
                    s.cookies = mine
                self._save(s, spec)
                return
            fresh = await self._read_qr(page, s.platform)   # 站点过期换码时跟着换
            if fresh and fresh != qr:
                qr = fresh
                with self._sessions_lock:
                    s.qr, s.qr_at = qr, time.time()
        with self._sessions_lock:
            s.status = "error"
            s.message = "5 分钟内没扫上码，点「刷新二维码」重来"

    def _save(self, s: Session, spec: dict[str, Any]) -> None:
        """登录态到手就入库。搜题酱进号池，其它平台交给面板手动保存。"""
        if spec.get("target") != "pool":
            with self._sessions_lock:
                s.status = "captured"
                s.message = f"已抓到 {len(s.cookies)} 条 Cookie，点「保存」入库"
            return
        try:
            aid = pool.add(s.label, [{"name": c["name"], "value": c["value"]}
                                     for c in s.cookies])
        except Exception as exc:  # noqa: BLE001
            with self._sessions_lock:
                s.status = "error"
                s.message = f"登录成功但入库失败：{exc}"
            return
        with self._sessions_lock:
            s.added = aid
            s.status = "captured"
            s.message = f"扫码登录成功，已加入号池 #{aid}（{len(s.cookies)} 条 Cookie）"

    # ------------------------------------------------------------ window 通道
    async def _run_password(self, s: Session, url: str, ctx: Any) -> None:
        """账号密码登录：填表 → 点登录 → 轮询 Cookie。

        只在 `spec["password_login"]` 为真的平台上可用（目前只有学习通）。

        为什么必须「填表 + 点按钮」而不是直接 POST `/fanyalogin`：
        页面提交前会自己把手机号和密码 AES-CBC 加密（key 是页面里的
        `transferKey`，Pkcs7 填充），那个密钥和 crypto-js 都在页面上下文里。
        在外面重写一遍加密等于赌平台的算法不变，不如直接用它的函数。

        图形验证码 / 短信验证挡住时，把状态写成 error 并把挡路的字段名带出去，
        让用户知道要去面板上手动处理 —— 不静默重试，那只会把账号打到风控。
        """
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        with self._sessions_lock:
            s._ctx = ctx
            s.status = "waiting"
            s.message = f"正在用账号密码登录：{PLATFORMS[s.platform]['name']}"
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        # 表单是服务端渲染的，但 login.js 要挂上才有点击行为
        await page.wait_for_selector("#phone", timeout=20_000)
        await page.wait_for_timeout(800)

        filled = await page.evaluate(CX_FILL_PWD_JS,
                                     {"account": s.account, "password": s.password})
        with self._sessions_lock:
            s.password = ""                    # 交出去就抹掉，别留在内存里
        if not filled.get("ok"):
            with self._sessions_lock:
                s.status, s.message = "error", f"填表失败：{filled.get('why')}"
            return

        spec = PLATFORMS[s.platform]
        for i in range(60):                    # 60 × 1.5s = 90 秒
            await asyncio.sleep(1.5)
            cookies = await ctx.cookies()
            names = {c["name"] for c in cookies}
            if spec["marker"] in names and any(
                    d in c["domain"] for c in cookies for d in spec["domains"]):
                mine = [c for c in cookies
                        if any(d in c["domain"] for d in spec["domains"])]
                with self._sessions_lock:
                    s.cookies = mine
                self._save(s, spec)
                return
            # 每 3 轮查一次有没有被验证码/错误挡住
            if i % 3 == 2:
                blk = await page.evaluate(CX_PWD_BLOCKER_JS)
                if blk.get("need_code") or blk.get("captcha_img"):
                    with self._sessions_lock:
                        s.status = "error"
                        s.message = ("被图形验证码挡住了，这个号只能在有屏幕的电脑上"
                                     "手动登录一次（或改用扫码）")
                    return
                if blk.get("error_text"):
                    with self._sessions_lock:
                        s.status = "error"
                        s.message = f"登录失败：{blk['error_text'][:120]}"
                    return
        with self._sessions_lock:
            s.status = "error"
            s.message = "90 秒内没等到登录态，检查账号密码是否正确"

    async def _run_window(self, s: Session, url: str, ctx: Any, note: str) -> None:
        spec = PLATFORMS[s.platform]
        with self._sessions_lock:
            s._ctx = ctx
            s.status = "waiting"
            s.message = f"请在打开的窗口里登录：{spec['name']}" + note
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        for _ in range(400):                       # 400 × 1.5s = 10 分钟
            cookies = await ctx.cookies()
            names = {c["name"] for c in cookies}
            if spec["marker"] in names and any(
                    d in c["domain"] for c in cookies for d in spec["domains"]):
                with self._sessions_lock:
                    s.cookies = [c for c in cookies
                                 if any(d in c["domain"] for d in spec["domains"])]
                    s.status = "captured"
                    s.message = f"检测到登录态（{spec['marker']}），可以入库了"
                return
            await asyncio.sleep(1.5)
        with self._sessions_lock:
            s.status = "error"
            s.message = "10 分钟内没等到登录态（可手动点“抓取当前 Cookie”）"

    # ------------------------------------------------------------ 主流程
    async def _run(self, s: Session, url: str) -> None:
        spec = PLATFORMS[s.platform]
        qr_mode = spec.get("mode") == "qr"
        # 账号密码也要 headless（容器里没屏），所以按「不需要窗口」处理
        pwd_mode = bool(spec.get("password_login")) and bool(s.account)
        headless = qr_mode or pwd_mode
        if not headless and not can_show_window():
            with self._sessions_lock:
                s.status = "error"
                s.message = ("当前环境没有显示器，登录窗口打不开。请在有屏幕的电脑上"
                             "登录后用 tools/export_pool.py 导出，再到这边导入。")
            return
        ctx = None
        prof = self._profile_dir(s.platform, s.label)
        with self._sessions_lock:
            self._runs[s.sid] = asyncio.current_task()
        try:
            pw = await self._ensure_pw()
            # 先把占着同一档案目录的孤儿收掉，否则新的 launch 会被 ProcessSingleton
            # 转发进那个实例并顶一个空白标签到前台。
            killed = await asyncio.get_running_loop().run_in_executor(
                None, _evict_profile_holders, prof)
            note = f"（已清理 {len(killed)} 个残留浏览器进程）" if killed else ""
            ctx = await pw.chromium.launch_persistent_context(
                str(prof), headless=headless,
                locale=get_config().farm.locale,
                timezone_id=get_config().farm.timezone,
                args=["--no-first-run", "--no-default-browser-check",
                      "--disable-blink-features=AutomationControlled"],
                **({"viewport": {"width": 900, "height": 900}} if headless
                   else {"no_viewport": True}),
            )
            if pwd_mode:
                await self._run_password(s, url, ctx)
            elif qr_mode:
                await self._run_qr(s, url, ctx, prof, note)
            else:
                await self._run_window(s, url, ctx, note)
        except asyncio.CancelledError:
            with self._sessions_lock:
                s.status, s.message = "closed", "登录任务已取消"
            raise
        except Exception as exc:  # noqa: BLE001
            with self._sessions_lock:
                s.status = "error"
                s.message = f"{type(exc).__name__}: {exc}"
        finally:
            with self._sessions_lock:
                name = self._profile_name(s.platform, s.label)
                if self._pending.get(name) == s.sid:
                    self._pending.pop(name, None)
                self._runs.pop(s.sid, None)
                # window 通道登录成功后保留 ctx，面板还能「抓取当前 Cookie」；
                # 扫码通道已经把 Cookie 入库了，没有留浏览器的理由。
                keep = s.status == "captured" and not qr_mode
                if not keep and s._ctx is ctx:
                    s._ctx = None
            if ctx is not None and not keep:
                try:
                    await ctx.close()
                except Exception as exc:  # noqa: BLE001
                    print(f"[login] context close failed ({s.sid}): {exc}")

    # ------------------------------------------------------------ 对外
    def _reuse_live(self, platform: str, label: str) -> Session | None:
        """同一档案上已经有活着的会话（或正在拉起）时，返回那一条。

        同一 `--user-data-dir` 不允许开第二个浏览器：Chromium 会把新命令行转发
        进已有实例并顶到前台，于是「输入框点得动却打不进字」。所以一律复用。
        """
        name = self._profile_name(platform, label)
        with self._sessions_lock:
            pending = self._pending.get(name)
            if pending:
                s = self.sessions.get(pending)
                if s is not None:
                    return s
            for s in self.sessions.values():
                if s._ctx is None or s.status in ("closed", "error"):
                    continue
                if self._profile_name(s.platform, s.label) == name:
                    return s
        return None

    def start(self, platform: str, label: str, url: str | None = None,
              account: str = "", password: str = "") -> dict[str, Any]:
        """开一个登录会话。

        `account`/`password` 给了就走**账号密码登录**（目前只有学习通支持，
        见 `spec["password_login"]`）；不给就走平台默认通道（qr / window）。
        账号密码只留在内存里，`_run_password` 交出去就立刻抹掉 `s.password`。
        """
        if platform not in PLATFORMS:
            raise KeyError(f"platform 必须是 {sorted(PLATFORMS)}")
        spec = PLATFORMS[platform]
        if (account or password) and not spec.get("password_login"):
            raise ValueError(f"{spec['name']} 不支持账号密码登录")
        # 每次开新会话前先清旧的：字典只清不补，否则点 N 次登录就会留 N 个
        # playwright context 在这条 loop 线程上。
        self.sweep()
        live = self._reuse_live(platform, label)
        if live is not None:
            out = live.public()
            out["reused"] = True
            out["message"] = (f"这个账号的登录已经开着（{live.label}），"
                              + ("直接用面板里那张二维码扫码即可" if out["mode"] == "qr"
                                 else "已切到前台，直接在那个窗口里完成登录即可"))
            return out
        sid = uuid.uuid4().hex[:10]
        s = Session(sid=sid, platform=platform, label=label,
                    account=account.strip(), password=password)
        name = self._profile_name(platform, label)
        with self._sessions_lock:
            self.sessions[sid] = s
            self._pending[name] = sid
        try:
            self._submit(self._run(s, url or PLATFORMS[platform]["url"]))
        except Exception:
            with self._sessions_lock:
                self.sessions.pop(sid, None)
                if self._pending.get(name) == sid:
                    self._pending.pop(name, None)
            raise
        with self._sessions_lock:
            out = s.public()
        out["reused"] = False
        return out

    def get(self, sid: str) -> dict[str, Any]:
        with self._sessions_lock:
            s = self.sessions.get(sid)
            if not s:
                raise KeyError(sid)
            return s.public()

    def qr_image(self, sid: str) -> str:
        """当前这张二维码的 dataURL（面板拉图用，不塞进状态轮询里）。"""
        with self._sessions_lock:
            s = self.sessions.get(sid)
            if not s:
                raise KeyError(sid)
            return s.qr

    def refresh_qr(self, sid: str) -> dict[str, Any]:
        """手动换一张二维码（扫不出来或者过期了）。"""
        with self._sessions_lock:
            s = self.sessions.get(sid)
            if not s:
                raise KeyError(sid)
            ctx = s._ctx
        if ctx is None:
            raise RuntimeError("二维码已经关掉了，重新点「扫码添加」")

        async def job() -> str:
            pages = ctx.pages
            if not pages:
                raise RuntimeError("登录页面已经关掉了")
            page = pages[0]
            # 搜题酱要「点扫码区」才换码；学习通是刷新页面重出码。
            opener = QR_OPENERS.get(s.platform)
            if opener is not None:
                await page.evaluate(DX_QR_REFRESH_JS)
            else:
                await page.goto(PLATFORMS[s.platform]["url"],
                                wait_until="domcontentloaded", timeout=40_000)
            await page.wait_for_timeout(1500)
            return await self._read_qr(page, s.platform)

        qr = self._submit(job()).result(timeout=40)
        with self._sessions_lock:
            if not qr:
                return {"ok": False, "message": "没取到新二维码，稍后再试", **s.public()}
            s.qr, s.qr_at = qr, time.time()
            s.message = "二维码已刷新，重新扫一下"
            return {"ok": True, **s.public()}

    def capture(self, sid: str) -> dict[str, Any]:
        with self._sessions_lock:
            s = self.sessions[sid]

        async def grab():
            if s._ctx is None:
                raise RuntimeError("浏览器没起来")
            spec = PLATFORMS[s.platform]
            cookies = await s._ctx.cookies()
            s.cookies = [c for c in cookies
                         if any(d in c["domain"] for d in spec["domains"])]
            names = {c["name"] for c in s.cookies}
            if spec["marker"] in names:
                s.status = "captured"
                s.message = f"手动抓取到 {len(s.cookies)} 条（含 {spec['marker']}）"
            else:
                s.status = "waiting"
                s.message = (f"抓到 {len(s.cookies)} 条，但没有登录态 {spec['marker']}——"
                             "确认窗口里已经登录成功")
            return s.public()

        return self._submit(grab()).result(timeout=30)

    def close(self, sid: str) -> dict[str, Any]:
        with self._sessions_lock:
            s = self.sessions[sid]

        async def shutdown():
            task = self._runs.get(s.sid)
            if task is not None and not task.done():
                task.cancel()
            if s._ctx is not None:
                try:
                    await s._ctx.close()
                except Exception as exc:  # noqa: BLE001
                    print(f"[login] context close failed ({s.sid}): {exc}")
            with self._sessions_lock:
                s._ctx = None
                s.qr = ""
                s.status = "closed"
                s.message = "已关闭"
                self._runs.pop(s.sid, None)
                return s.public()

        out = self._submit(shutdown()).result(timeout=60)
        # 关闭即摘除：留着这条 session 只是内存和 context 引用，没有别的用处。
        with self._sessions_lock:
            self.sessions.pop(sid, None)
        return out

    def sweep(self, max_age: float = 1800) -> None:
        """清掉很久以前就结束的会话，并把它们的浏览器关掉。"""
        cutoff = time.time() - max_age
        with self._sessions_lock:
            expired = [(sid, sess) for sid, sess in self.sessions.items()
                       if sess.started_at <= cutoff
                       and sess.status in ("closed", "captured", "error")]
            for sid, _sess in expired:
                self.sessions.pop(sid, None)

        async def close_expired() -> None:
            for sid, sess in expired:
                ctx, sess._ctx = sess._ctx, None
                if ctx is not None:
                    try:
                        await ctx.close()
                    except Exception as exc:  # noqa: BLE001
                        print(f"[login] sweep context close failed ({sid}): {exc}")
        if expired and not self._closed:
            try:
                self._submit(close_expired()).result(timeout=30)
            except Exception as exc:  # noqa: BLE001
                print(f"[login] sweep failed: {exc}")


login_manager = LoginManager()
