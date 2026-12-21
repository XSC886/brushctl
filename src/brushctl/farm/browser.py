"""浏览器槽位：一个槽 = 一个 persistent context + 原始扩展。

要点
  * 扩展必须用 --load-extension 装进每个 context（各自独立 user_data_dir，
    chrome.storage.local 因此天然按学习者隔离）。
  * 必须关掉后台节流，否则非焦点标签页的定时器会被降到 1 次/分钟，刷课心跳断。
  * headless=True 用 chromium 的新无头，扩展可正常加载；调试时改 config 即可。
"""
from __future__ import annotations

import asyncio
import os
import shutil
import signal
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import urlparse

from playwright.async_api import BrowserContext, Page, async_playwright

from ..config import get_config
from . import cdnfix

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh']});
window.chrome = window.chrome || {runtime: {}};
"""

# 让页面相信自己在「前台、被聚焦」。
#
# 为什么需要：headless 槽位里的标签页会被 Chromium 标成 hidden，学习通学生端在
# 播放二十几秒后会把 cards 内容整块卸载（iframe / .ans-attach-ct 全没了，页面 URL
# 却还是 studentstudy），表现为 `video frame lost`、每节白跑。
FOREGROUND_JS = """
(() => {
  const HIDDEN = ['hidden', 'prerender', 'unloaded'];
  const fake = (name, value) => {
    try { Object.defineProperty(document, name, {get: () => value, configurable: true}); }
    catch (e) {}
  };
  fake('hidden', false);
  fake('webkitHidden', false);
  fake('visibilityState', 'visible');
  fake('webkitVisibilityState', 'visible');
  document.hasFocus = () => true;
  Object.defineProperty(document, 'onvisibilitychange', {get: () => null, set: () => {}});
  // 把 visibilitychange / blur / freeze 事件吞掉，别让页面自己发现被切走
  for (const t of ['visibilitychange', 'webkitvisibilitychange', 'blur', 'freeze', 'pagehide']) {
    window.addEventListener(t, (e) => { e.stopImmediatePropagation(); }, true);
  }
  // requestAnimationFrame 在 hidden 标签页里会被掐；这里兜一个定时器版本
  const rawRaf = window.requestAnimationFrame;
  window.requestAnimationFrame = (cb) => (document.hidden ? setTimeout(() => cb(performance.now()), 16)
                                                         : rawRaf.call(window, cb));
  void HIDDEN;
})();
"""

# 前台相关的启动参数：不被判定为后台/被遮挡，定时器不降频
FOREGROUND_ARGS = (
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-background-timer-throttling",
    "--disable-features=CalculateNativeWinOcclusion",
    "--autoplay-policy=no-user-gesture-required",
)

# 每个槽位一套指纹。学习通 detect 按「设备」判换号：两个账号同时刷时，如果两边的
# UA 和视口一模一样，服务端会认成同一台设备在换号，于是互踢（日志里 played 整齐停在
# 115 秒）。用户自己开两个不同浏览器刷就没事，差的就是这一层。
FINGERPRINTS = (
    {"ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
           "Chrome/131.0.0.0 Safari/537.36", "w": 1280, "h": 800, "dpr": 1.0},
    {"ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
           "Chrome/132.0.0.0 Safari/537.36", "w": 1366, "h": 768, "dpr": 1.25},
    {"ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
           "Chrome/133.0.0.0 Safari/537.36", "w": 1440, "h": 900, "dpr": 1.5},
    {"ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
           "Chrome/134.0.0.0 Safari/537.36", "w": 1600, "h": 900, "dpr": 2.0},
)

# 一次登录要在这些站点的所有子域生效，所以缺 domain 的 Cookie 统一挂到根域上。
ROOT_DOMAINS = (
    "chaoxing.com", "xuexitong.com", "chaoxing.net",   # 超星/学习通
    "zhihuishu.com",                                   # 智慧树
    "sflep.com",                                       # Welearn
    "ouchn.cn",                                        # 国开
    "daxuesoutijiang.com",                             # 搜题酱
)


def _cookie_domain(host: str | None) -> str | None:
    """把 host 归到「根域」并带上前导点。

    `mooc1.chaoxing.com` → `.chaoxing.com`（不是 `.mooc1.chaoxing.com`）。
    学习通的 _uid / JSESSIONID 要在 i. / mooc1. / mooc2-ans. / passport2. 之间共用，
    只绑死一个子域时，跳到课程页就是未登录 —— 那就是「目录 0 节」的真因。
    """
    if not host:
        return None
    host = host.lower().lstrip(".")
    for d in ROOT_DOMAINS:
        if host == d or host.endswith("." + d):
            return "." + d
    parts = host.split(".")
    if len(parts) >= 2:                      # 未知站点：退化成后两段
        return "." + ".".join(parts[-2:])
    return "." + host


def clean_profile_lock(profile: Path | str) -> list[str]:
    """清掉一个浏览器 profile 的残留锁，以及还占着它的孤儿 Chromium 进程。

    Chromium 用 `SingletonLock`（一个符号链接，内容是 `<hostname>-<pid>`）标记
    profile 归谁用。进程被 SIGKILL / 容器重启 / 页面崩掉之后，这个锁会留下来，
    而且大概率是**悬空符号链接** —— 之后每次启动都报
    "The profile appears to be in use by another Chromium process"，必须手工清。

    这里做两件事：
      1. 扫 /proc，杀掉 cmdline 里还指向这个 profile 的孤儿 chrome（不会误伤本进程）
      2. 删掉 Singleton*（包括悬空符号链接，os.path.exists 对悬空链接返回 False）

    返回做过的事，方便写日志。
    """
    profile = Path(profile)
    done: list[str] = []
    target = str(profile)
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        pids = []
    for pid in pids:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmd = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        if "chrome" in cmd and target in cmd:
            try:
                os.kill(int(pid), signal.SIGKILL)
                done.append(f"kill:{pid}")
            except OSError:
                pass
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        p = profile / name
        if p.is_symlink() or p.exists():
            try:
                p.unlink()
                done.append(name)
            except OSError:
                pass
    return done


def merge_chromium_args(*groups: Iterable[str]) -> list[str]:
    """合并多份 Chromium 参数，`--disable-features=` / `--enable-features=` 按逗号取并集。

    为什么不能简单 `dict.fromkeys(...)` 去重：Chromium 对同名开关**只认最后一条**，
    而 `dict.fromkeys` 只认「完全相同的整串」。于是 config.yaml 里的
    `--disable-features=MediaEngagementBypassAutoplayPolicies` 与代码里写死的
    `--disable-features=CalculateNativeWinOcclusion` 会同时留在命令行上，
    前者被后者整条覆盖 —— 静默失效，而且没有任何报错。
    """
    out: list[str] = []
    features: dict[str, list[str]] = {}
    seen_prefix = {"--disable-features=": "disable", "--enable-features=": "enable"}
    for group in groups:
        for arg in group:
            prefix = next((p for p in seen_prefix if arg.startswith(p)), None)
            if prefix is None:
                if arg not in out:
                    out.append(arg)
                continue
            key = seen_prefix[prefix]
            bucket = features.setdefault(key, [])
            for item in arg[len(prefix):].split(","):
                item = item.strip()
                if item and item not in bucket:
                    bucket.append(item)
    for key in ("disable", "enable"):
        if features.get(key):
            out.append(f"--{key}-features=" + ",".join(features[key]))
    return out


def extension_args(extension_dir: str | Path | None = None) -> list[str]:
    """`--load-extension` 那一对参数。给「看得见的浏览器」复用。

    为什么要单独提出来：刷课槽位走 `config.farm.chromium_args`（里面已经
    `{extension_dir}` 插值过），而 `api/browse.py` 给学习者开的是另一次
    `launch_persistent_context`，它原来只写了 3 个参数 —— 于是可见窗口里
    **没有装插件**。

    只给 `--load-extension` 不够：不配 `--disable-extensions-except` 时，
    Playwright 的 persistent context 会把它自己那套默认扩展策略套上去，
    手动加载的条目常常被静默忽略。两个一起给才稳。

    目录里必须有 `manifest.json`，否则 Chromium 会**直接拒绝启动**（不是忽略
    这个参数）。所以这里先探一下，没有就返回空列表 —— 宁可没有插件，
    也不能让用户点「打开浏览器」得到一个启动失败。
    """
    root = Path(extension_dir or get_config().farm.extension_dir)
    if not (root / "manifest.json").is_file():
        return []
    return [f"--disable-extensions-except={root}", f"--load-extension={root}"]


# 加载扩展**必须**用 Playwright 的完整 Chromium 构建（`channel="chromium"`）。
#
# 2026-12-09 实测（Chromium 159，Playwright 自带 chromium-1255）：
#
#   channel 不给（默认）  → Playwright 起的是 `chromium_headless_shell`，
#                            它是一个**精简的 headless 壳**，压根没有扩展子系统，
#                            `--load-extension` 被静默忽略：
#                            CDP Target 列表里扩展 target 数 = 0
#   channel="chromium"   → 完整构建，headless=True 下扩展正常加载，= 1
#
# 这解释了为什么刷课槽位（`BrowserSlot.start()` 本来就写了
# `channel="chromium"`）一直有插件，而 `api/browse.py` 里那次启动没有。
# 这个差异跟 `--disable-extensions-except`、`--disable-features` 都无关，
# 只跟用哪个二进制有关 —— 别再从参数列表里找了。
CHROMIUM_CHANNEL = "chromium"


class BrowserSlot:
    def __init__(self, index: int) -> None:
        self.index = index
        self.cfg = get_config().farm
        self.profile = Path(self.cfg.profile_root) / f"slot{index}"
        self.context: BrowserContext | None = None
        self._pw = None
        self.extension_id: str | None = None

    # ---------- 生命周期 ----------

    async def start(self) -> None:
        if self.context:
            return
        self.profile.mkdir(parents=True, exist_ok=True)
        # 上次没退干净会留下 profile 锁，启动前清掉，否则 Chrome 会弹
        # "profile appears to be in use" 或者直接起不来。
        leftovers = clean_profile_lock(self.profile)
        if leftovers:
            print(f"[slot{self.index}] 清理残留: {leftovers}")
        self._pw = await async_playwright().start()
        kwargs: dict[str, Any] = dict(
            user_data_dir=str(self.profile),
            headless=self.cfg.headless,
            locale=self.cfg.locale,
            timezone_id=self.cfg.timezone,
            args=merge_chromium_args(self.cfg.resolved_args(), FOREGROUND_ARGS),
            ignore_default_args=["--enable-automation"],
        )
        # 每个槽位给一套不同的浏览器指纹（UA / 视口 / devicePixelRatio）。
        # 原因：学习通 detect 模块按「设备」判换号，同一台机器上两个账号同时刷时，
        # 如果两个实例的 UA 和视口一模一样，服务端会认成同一台设备在换号，两边互踢。
        # 用户自己用两个不同浏览器（或两台机器）刷就没事，正是差在这里。
        fp = FINGERPRINTS[self.index % len(FINGERPRINTS)]
        kwargs["user_agent"] = fp["ua"]
        kwargs["viewport"] = {"width": fp["w"], "height": fp["h"]}
        kwargs["device_scale_factor"] = fp["dpr"]
        try:
            try:
                self.context = await self._pw.chromium.launch_persistent_context(
                    channel="chromium", **kwargs)
            except Exception as exc:
                # 仅当报错明确指向 channel 不存在时，回退 Playwright 自带 Chromium。
                msg = str(exc).lower()
                if not any(token in msg for token in ("executable doesn't exist", "executable does not exist", "channel 'chromium'")):
                    raise
                self.context = await self._pw.chromium.launch_persistent_context(**kwargs)

            self.context.set_default_timeout(30_000)
            if self.cfg.stealth:
                await self.context.add_init_script(STEALTH_JS)
            await self.context.add_init_script(FOREGROUND_JS)
            await cdnfix.install(self.context)
            await self._resolve_extension_id()
        except BaseException:
            try:
                if self.context is not None:
                    await self.context.close()
            except Exception:  # noqa: BLE001
                pass
            finally:
                self.context = None
            try:
                if self._pw is not None:
                    await self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
            finally:
                self._pw = None
            raise

    async def stop(self) -> None:
        if self.context:
            try:
                await self.context.close()
            finally:
                self.context = None
        if self._pw:
            await self._pw.stop()
            self._pw = None

    async def _resolve_extension_id(self) -> None:
        """等扩展的 service worker 起来，从 URL 里取扩展 ID。"""
        assert self.context
        sw = None
        if self.context.service_workers:
            sw = self.context.service_workers[0]
        else:
            try:
                sw = await self.context.wait_for_event("serviceworker", timeout=15_000)
            except Exception:
                return
        self.extension_id = sw.url.split("/")[2]

    # ---------- 导航 ----------

    async def seed_cookies(self, cookies: Iterable[Mapping[str, Any]],
                           default_domain: str | None = None) -> None:
        """把 Cookie 播进 context。

        `default_domain`：Cookie 里既没有 domain 也没有 url 时用它兜底。手工粘贴的
        Cookie 头、或某些平台导出的对象常常只有 name/value，Chromium 会直接报
        `Cookie should have a url or a domain/path pair` 整批拒绝 —— 之前扫智慧树
        学习者就是这个错。
        """
        assert self.context
        prepared = [self._normalize_cookie(c, default_domain) for c in cookies]
        prepared = [c for c in prepared if c]
        if prepared:
            await self.context.add_cookies(prepared)

    @staticmethod
    def _normalize_cookie(c: Mapping[str, Any],
                          default_domain: str | None = None) -> dict[str, Any] | None:
        name, value = c.get("name"), c.get("value")
        if not name:
            return None
        out: dict[str, Any] = {"name": str(name), "value": str(value or "")}
        domain = c.get("domain") or c.get("url") or default_domain
        if domain and str(domain).startswith("http"):
            out["url"] = str(domain)
        else:
            # 注意：domain 的前导点必须保留。去掉点会让 Cookie 变成 host-only，
            # 只在 chaoxing.com 本域发送，i.chaoxing.com / mooc1.chaoxing.com 收不到，
            # 表现就是"播了 Cookie 仍然是未登录"。
            if not domain:
                # 没 domain 也没兜底域 → 丢掉这一条，别让整批 add_cookies 报错
                return None
            out["domain"] = str(domain)
            out["path"] = c.get("path", "/")
        # 注意：expires <= 0 表示会话 Cookie（Chromium 里 -1）。若把 -1 传给 add_cookies，
        # 会被当成"已过期"直接丢掉 —— 学习通的 _uid/JSESSIONID 正是会话 Cookie，
        # 传错的后果就是"播了 Cookie 但仍然是未登录"。所以只在正数时才带 expires。
        try:
            exp = float(c.get("expires") or 0)
        except (TypeError, ValueError):
            exp = 0
        if exp > 0:
            out["expires"] = exp
        return out

    async def claim(self, learner_id: Any) -> None:
        """把这个槽位认给某个学习者。换人时才清登录态，同一个人复用同一会话。

        为什么不能每次开页都清：清了 Cookie 再重播，在学习通眼里就是「又一台设备登录」，
        detect.chaoxing.com/api/monitor_temp 会把上一次的会话判成被顶掉，于是每隔
        一两分钟就踢一次页 —— 自己踢自己。同一个人重开页面必须沿用同一个会话。
        """
        if getattr(self, "_learner_id", None) == learner_id:
            return
        await self.purge()
        self._learner_id = learner_id

    async def new_page(self, url: str, cookies: Iterable[Mapping[str, Any]] = (),
                       clean: bool = False) -> Page:
        assert self.context, "slot not started"
        # 槽位是复用的：上一个学习者播进去的 _uid / JSESSIONID / route 会留在 context 里，
        # 再播下一个账号就变成「同一个浏览器同时登着两个学习通号」——学习通服务端会把
        # 其中一边踢回首页（detect.chaoxing.com/api/monitor_temp?mes=您的账号于…登录）。
        # 所以每次开新页面前先把 Cookie 清干净。
        if clean:
            try:
                await self.context.clear_cookies()
            except Exception:  # noqa: BLE001
                pass
        # 手工粘贴的 Cookie 只有 name/value，必须给个域才能播进去。
        # 这里不能用目标页的 host —— 学习通的登录态（_uid / JSESSIONID / fid …）要发给
        # chaoxing.com 全家的子域（i. / mooc1. / mooc2-ans. / passport2. / mooc-ans.），
        # 只写给 mooc1.chaoxing.com 的话，跳到 mooc2-ans 的课程页就是未登录，
        # 表现正是「目录 0 节 / 没读到目录」。
        host = urlparse(url).hostname or None
        await self.seed_cookies(cookies, default_domain=_cookie_domain(host))
        page = await self.context.new_page()
        # ⚠️ 必须显式给 timeout。不给的话走 `context.set_default_timeout(30_000)`
        # （见 start()），而 `visit/interaction` 是 302 链：慢的时候 30 秒不够，
        # 一次性 `TimeoutError` 就会让整门课判失败、白烧一次 attempts。
        # 实测 10:29:34 那次失败就是这里（日志里那个 30000ms 不是 chaoxing._goto
        # 的 60 秒，而是这条默认超时）。
        await self._goto_with_retry(page, url)
        return page

    @staticmethod
    async def _goto_with_retry(page, url: str, tries: int = 2,
                               timeout_ms: int = 90_000) -> None:
        """首次导航带重试：302 链偶发卡死，重试一次基本都能过。"""
        last: Exception | None = None
        for attempt in range(max(1, tries)):
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                return
            except Exception as exc:  # noqa: BLE001  导航超时/中断都值得再试
                last = exc
                if attempt + 1 >= tries:
                    break
                await asyncio.sleep(3.0)
        if last is not None:
            raise last

    async def fresh_cookies(self) -> list[dict[str, Any]]:
        assert self.context
        return await self.context.cookies()

    async def purge(self) -> None:
        """把槽位恢复成"没登过任何人"：清 Cookie、关掉所有页面。

        必须做，不能只在 new_page 里清。槽位是常驻的 persistent context，
        上一个任务留下的 _uid / JSESSIONID / route 会一直留在 context 里并写进 profile；
        下次同一个账号在**另一个**槽位重新登录时，服务端就看到"同一账号两台设备在线"，
        detect.chaoxing.com/api/monitor_temp 会把先登录的那一边踢回首页 ——
        表现就是视频播 100 多秒整页跳走，四个槽位轮着踢。
        """
        assert self.context, "slot not started"
        try:
            await self.context.clear_cookies()
        except Exception:  # noqa: BLE001
            pass
        try:
            for pg in list(self.context.pages):
                try:
                    await pg.close()
                except Exception:  # noqa: BLE001
                    pass
            await self.context.new_page()
        except Exception:  # noqa: BLE001
            pass
        try:
            # 让清掉的 Cookie 真正落到 profile，别等进程退出
            await self.context.storage_state()
        except Exception:  # noqa: BLE001
            pass
        self._learner_id = None

    async def reset_profile(self) -> None:
        """清掉槽位 profile（换学习者 / 账号被封时用）。"""
        await self.stop()
        shutil.rmtree(self.profile, ignore_errors=True)
        self.profile.mkdir(parents=True, exist_ok=True)


class SlotPool:
    """固定数量的槽位，谁空谁接活。"""

    def __init__(self, n: int | None = None) -> None:
        self.n = n or get_config().farm.slots
        self.slots = [BrowserSlot(i) for i in range(self.n)]
        self._free: asyncio.Queue[BrowserSlot] = asyncio.Queue()
        for s in self.slots:
            self._free.put_nowait(s)

    async def acquire(self) -> BrowserSlot:
        return await self._free.get()

    def release(self, slot: BrowserSlot) -> None:
        self._free.put_nowait(slot)

    async def release_clean(self, slot: BrowserSlot) -> None:
        """关闭多余页面并归还槽位。会话隔离由 BrowserSlot.claim 处理。"""
        try:
            if slot.context is not None:
                pages = list(slot.context.pages)
                # 留最后一页给下一个任务用（BrowserSlot.purge/new_page 会自己开新页）
                for pg in pages[:-1]:
                    try:
                        await pg.close()
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.release(slot)

    async def start_all(self) -> None:
        # 串行启动，避免同时拉起 N 个 chromium 抢磁盘
        for s in self.slots:
            try:
                await s.start()
            except Exception as exc:  # noqa: BLE001
                print(f"[slot{s.index}] 启动失败: {type(exc).__name__}: {exc}"
                      "  (先跑 python -m playwright install chromium)")

    async def stop_all(self) -> None:
        for s in self.slots:
            await s.stop()