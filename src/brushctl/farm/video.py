"""视频控制器：不走插件也能把 chaoxing 的课程视频播完。

为什么要它
----------
插件的「视频助手」是按它自己认的页面结构去点播放的；学习通 2026 版把章节内容
塞进了 `mooc1.chaoxing.com/ananas/modules/video/index.html` 这个 iframe，插件
拿不到里面的 `<video>`（我们实测：点了「视频助手」只上报了 brush_cx 事件，
`video.paused` 一直是 True）。而直接对 iframe 里的 `<video>` 调 play() + 设
playbackRate 是**可以正常播、正常上报进度**的（实测 dur=2245s，currentTime 会走）。

所以这里实现一个最小的控制器：
  * 找视频 iframe → 拿 <video>
  * mute + playbackRate + play()
  * 轮询守护：被暂停（弹题/失焦/缓冲）就重新 play；元素被换掉就重新拿
  * 播到 remaining 小于阈值就算这一节过完

它只碰 DOM 与 `<video>`，不伪造任何上报：进度由页面自己的播放器上报。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from playwright.async_api import Frame, Page

VIDEO_FRAME_HINT = "ananas/modules/video"

STATE_JS = """() => {
  const v = document.querySelector('video[data-brc-pick]') || document.querySelector('video');
  if (!v) return null;
  return {t: v.currentTime || 0, dur: Number.isFinite(v.duration) ? v.duration : 0,
          paused: v.paused, rate: v.playbackRate, rs: v.readyState, muted: v.muted,
          ended: v.ended, network: v.networkState, media_error: v.error?.code,
          source_host: v.currentSrc ? new URL(v.currentSrc, location.href).hostname : ''};
}"""

PLAY_JS = """async (rate) => {
  const v = document.querySelector('video[data-brc-pick]') || document.querySelector('video');
  if (!v) return {ok: false, err: 'no video'};
  try { v.muted = true; } catch (e) {}
  if (rate && Math.abs(v.playbackRate - rate) > 0.01) {
    try { v.playbackRate = rate; } catch (e) {}
  }
  // readyState=0 + networkState=1（NETWORK_IDLE）表示「有 src 但从没开始加载」：
  // 学习通某些视频的 <video preload="none"> 只有在 play() 被调过之后才去取流。
  // 光轮询 duration 永远等不到（duration 是 NaN → dur=0），必须在这里主动踢一脚。
  if (v.readyState === 0) {
    try {
      if (v.preload === 'none') v.preload = 'auto';
      if (!v.getAttribute('src') && v.querySelectorAll('source').length === 0
          && v.src) { v.src = v.src; }
      v.load();
    } catch (e) {}
  }
  let msg = 'ok';
  if (v.paused || v.readyState === 0) {
    let timer;
    try {
      await Promise.race([v.play(), new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('media play timeout')), 5000);
      })]);
    } catch (e) { msg = String(e).slice(0, 100); }
    finally { clearTimeout(timer); }
  }
  return {ok: !v.paused && v.readyState >= 2, msg, t: v.currentTime,
          dur: Number.isFinite(v.duration) ? v.duration : 0,
          rate: v.playbackRate, muted: v.muted};
}"""


async def find_frame(page: Page, timeout_ms: int = 25_000) -> Frame | None:
    """等视频 iframe 出现（章节内容异步加载）。"""
    step = 500
    waited = 0
    while waited < timeout_ms:
        for fr in page.frames:
            if VIDEO_FRAME_HINT in fr.url:
                try:
                    if await asyncio.wait_for(fr.evaluate("() => !!document.querySelector('video')", timeout=min(2_000, timeout_ms)), timeout=min(2.5, timeout_ms / 1000)):
                        return fr
                except Exception:  # noqa: BLE001
                    continue
        await asyncio.sleep(step / 1000)
        waited += step
    return None


async def state(frame: Frame) -> dict[str, Any] | None:
    try:
        return await asyncio.wait_for(frame.evaluate(STATE_JS), timeout=8)
    except Exception:  # noqa: BLE001
        return None


PICK_VIDEO_JS = """() => {
  // 一个页面上往往不止一个 <video>：video.js 会先放一个占位的裸 video，等点开
  // 「大播放按钮」之后才创建/激活真正的那个。旧代码固定取 document.querySelector('video')
  // 拿到的可能正是那个永远 readyState=0 的占位元素 —— 表现就是 preload=none、
  // play() 一直不返回、duration 永远 NaN（dur=0）。
  const all = [...document.querySelectorAll('video')];
  let best = null, bestScore = -1;
  const info = all.map((v, i) => {
    const r = v.getBoundingClientRect();
    const area = Math.max(0, r.width) * Math.max(0, r.height);
    const dur = Number.isFinite(v.duration) && v.duration > 0 ? v.duration : 0;
    let score = area;
    if (dur > 0) score += 1e7;                 // 已经拿到时长 = 真播放器
    if (v.readyState > 0) score += 1e6;
    if (!v.getAttribute('src') && v.querySelectorAll('source').length === 0) score -= 5e6;
    if (score > bestScore) { bestScore = score; best = v; }
    return {i, area: Math.round(area), rs: v.readyState, ns: v.networkState,
            dur, preload: v.preload, paused: v.paused,
            src: (v.currentSrc || v.getAttribute('src') || '').slice(0, 90)};
  });
  if (best) best.setAttribute('data-brc-pick', '1');
  return {count: all.length, picked: best ? all.indexOf(best) : -1, info};
}"""


async def pick_video(frame: Frame) -> dict[str, Any]:
    """把「真正在播的那个 <video>」标记出来（data-brc-pick=1），并回报候选清单。"""
    try:
        return await asyncio.wait_for(frame.evaluate(PICK_VIDEO_JS), timeout=8)
    except TimeoutError:
        return {"err": "pick video timeout"}
    except Exception as exc:  # noqa: BLE001
        return {"err": str(exc)[:120]}




async def ensure_playing(frame: Frame, rate: float = 1.5) -> dict[str, Any]:
    try:
        return await asyncio.wait_for(frame.evaluate(PLAY_JS, rate), timeout=8)
    except TimeoutError:
        return {"ok": False, "err": "media play timeout"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "err": str(exc)[:120]}


# 学习通有不止一套播放器：有的直接给 <video> 一个可播的 src，有的（hls.js / xgplayer /
# videojs 一类）要先点它自己的「大播放按钮」，包装脚本才会把流挂到 <video> 上。
# 只对裸 <video> 调 play() 时，第二种情况会一直 readyState=0 / play() 5 秒不返回
# —— 实测 1.1、1.5、2.1、2.2、2.3 全卡在这，而 1.2、1.3、1.4 是第一种，正常播完。
CLICK_PLAY_JS = """() => {
  const sels = ['.vjs-big-play-button', '.xgplayer-start', '.prism-big-play-btn',
                '.vjs-play-control', '.play-btn', '.video-play', 'button[class*=play]',
                '[class*=big-play]', '[class*=start-btn]'];
  const hit = [];
  for (const s of sels) {
    for (const el of document.querySelectorAll(s)) {
      const r = el.getBoundingClientRect();
      if (r.width < 8 || r.height < 8) continue;      // 隐藏的不算
      try { el.click(); hit.push(s); } catch (e) {}
      if (hit.length >= 2) break;
    }
    if (hit.length >= 2) break;
  }
  const v = document.querySelector('video[data-brc-pick]') || document.querySelector('video');
  if (v) { try { v.click(); } catch (e) {} if (v.paused) { try { v.play(); } catch (e) {} } }
  const full = v ? (v.currentSrc || v.getAttribute('src') || '') : '';
  let buf = 0;
  try { buf = v && v.buffered ? v.buffered.length : 0; } catch (e) {}
  return {clicked: hit, rs: v ? v.readyState : -1,
          src_full: String(full), src_len: String(full).length,
          n_sources: v ? v.querySelectorAll('source').length : 0,
          preload: v ? v.preload : '', buffered: buf,
          vw: v ? v.videoWidth : 0, vh: v ? v.videoHeight : 0,
          err: v && v.error ? {code: v.error.code, msg: String(v.error.message || '').slice(0, 120)} : null,
          can_mp4: v ? v.canPlayType('video/mp4; codecs="avc1.42E01E"') : '',
          ct: v ? v.getAttribute('crossorigin') : '', autoplay: v ? v.autoplay : null};
}"""


async def click_play(frame: Frame) -> dict[str, Any]:
    """点播放器自己的播放键，逼它把流挂到 <video> 上（幂等，可以反复调）。"""
    try:
        return await asyncio.wait_for(frame.evaluate(CLICK_PLAY_JS), timeout=8)
    except TimeoutError:
        return {"err": "click play timeout"}
    except Exception as exc:  # noqa: BLE001
        return {"err": str(exc)[:120]}


SEEK_JS = """async (target) => {
  const v = document.querySelector('video[data-brc-pick]') || document.querySelector('video');
  if (!v) return {ok: false, err: 'no video'};
  const d = Number.isFinite(v.duration) ? v.duration : 0;
  if (!d) return {ok: false, err: 'no duration'};
  const want = Math.max(0, Math.min(Number(target) || 0, d - 0.5));
  try { v.currentTime = want; } catch (e) { return {ok: false, err: String(e).slice(0, 80)}; }
  // 跳转后要把播放推起来，否则停在 paused 等下一轮 poll（5 秒）
  try { await v.play(); } catch (e) {}
  return {ok: true, t: v.currentTime, dur: d};
}"""


async def seek_to(frame: Frame, seconds: float) -> dict[str, Any]:
    """把播放位置挪到 `seconds` 秒。

    为什么需要补尾：服务端的 `playTime` 是播放器**定时上报**的，最后一小段
    （实测差 20~30 秒）常常还没上报，于是 `isPassed` 一直是 false。以前的做法
    是「没通过就整段重播」，20 分钟的视频白跑两遍。有了这个函数就能跳到
    服务端自己记到的位置（再回退几秒做衔接），只补最后那几十秒。
    """
    try:
        return await asyncio.wait_for(frame.evaluate(SEEK_JS, seconds), timeout=8)
    except TimeoutError:
        return {"ok": False, "err": "seek timeout"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "err": str(exc)[:120]}



KICK_MARKS = ("/space/index", "detect.chaoxing.com/api/monitor", "/passport/login")


async def kicked(page: Page) -> bool:
    """页面被学习通踢回个人空间首页 / 跳到登录页 = 同一账号在别处登录过。

    实测：被踢时 URL 变成 `https://i.mooc.chaoxing.com/space/index?t=...`，并且之前会有一次
    `https://detect.chaoxing.com/api/monitor_temp?mes=您的账号于12:11在一台谷歌内核浏览器设备登录…`。
    这种失败重开这一节是没用的，得等一会儿让会话稳定下来（继续硬重试只会和另一端反复互顶）。
    """
    try:
        u = page.url or ""
    except Exception:  # noqa: BLE001
        return False
    return any(m in u for m in KICK_MARKS)


async def watch(page: Page, seconds: float | None = None, rate: float = 1.5,
                remain_ok: float = 1.0, poll: float = 5.0,
                max_hours: float = 4.0, on_tick=None,
                frame: Frame | None = None, resolve=None,
                is_fin=None, relost_wait: float = 45.0,
                stall_timeout: float = 45.0, on_quiz=None) -> dict[str, Any]:
    """守护播放，直到这一节播完。

    `seconds=None`（默认）＝不设短上限，一直守到这节结束：
      - 走到末尾（`ended`，或剩不到 `remain_ok` 秒）→ 算完成
      - 视频本身很长（40~50 分钟）也没问题，上限只有 max_hours（防卡死）
      - 每 poll 秒看一次：被暂停就重播、倍速被改回就重设、iframe 被换掉就重找

    ⚠️ `remain_ok` 默认从 8 秒收到 1 秒。服务端的通过线是
    `playTime >= attDuration`（实测 ratio 0.9769 / 0.9649 仍是 isPassed:false），
    8 秒的余量在 20 分钟的视频上就是 0.7%，足以让「播完了」和「平台认可了」
    之间永远差一截：一节播完 → 目录还是未完成 → 重开再播一遍 → 还是未完成。
    实测 46 节卡在这里，其中 6 节被整段重播（浪费 13 分钟）。

    `frame`：指定播哪一个视频。一个节里挂了好几个视频任务点时，它们的 iframe URL
    完全一样（只有版本号，没有 id），按 URL 找永远只会拿到第一个 —— 那就是
    「一节里 4 个视频只刷了 1 个」的原因。所以上层用 attach 的 iframe 句柄
    `content_frame()` 拿到准确的 frame 再传进来。

    `resolve`：`async () -> Frame|None`，按「第几个任务点」重新取 frame。平台会
    重载 attach 里的 iframe（学习通在页面被判后台时甚至把整套 cards 清空），
    只按最初的 Frame 对象轮询就会 `video frame lost`、整节白跑。给了 resolve 之后
    每次失联都先重新解析，`relost_wait` 秒内找回来就接着播同一个任务点。

    `is_fin`：`async () -> bool`，检查这个任务点是不是已经挂上 `ans-job-finished`。
    frame 找不回来但任务点已经判定完成时，直接算成功，不要白等。

    `on_quiz`：`async (frame) -> dict`，视频被暂停时先问它一句「这是不是弹题」。
    学习通的视频中途测验会把播放器主动暂停，光重播会被平台按回去，然后 45 秒
    触发 `media playback stalled`，整节白跑。给了这个回调之后，暂停分支的顺序变成
    「先作答，答完继续播；答不了（或没有弹题）再重播」。见 farm/videoquiz.py。
    约定返回 {"status": "correct"|"continued"|"next_question"} 表示这次暂停是弹题
    且已经处理完；其它任何值都当"不是弹题"，退回原来的重播逻辑。
    """
    QUIZ_OK = ("correct", "continued", "next_question")
    quiz_stats = {"asked": 0, "ok": 0, "last": {}}
    target = frame
    if target is None:
        target = await find_frame(page)
        if target is None:
            return {"ok": False, "err": "no video frame", "played": 0}

    hard_cap = float(seconds) if seconds else max_hours * 3600.0
    first = await state(target) or {}
    t0 = float(first.get("t") or 0)
    played = 0.0
    stalls = 0
    # 计时用墙钟，不用「sleep 了几次 × poll」。
    # `state()` / `ensure_playing()` / `find_frame()` 每次跨进程往返几百毫秒，
    # 按 sleep 累加会让 elapsed 稳定落后真实时间 —— hard_cap（4 小时）与
    # relost_wait（失联 45 秒）都会按假时间算，实际早超了还在等。
    t_start = time.monotonic()
    elapsed = 0.0
    last_t = t0
    last_advance = t_start
    last_play = {}
    lost = 0

    lost_since: float | None = None

    while elapsed < hard_cap:
        elapsed = time.monotonic() - t_start
        if await kicked(page):
            return {"ok": False, "err": "kicked", "played": round(played, 1),
                    "t": round(last_t, 1),
                    "note": "账号在别处登录，本页被学习通踢回首页"}
        if target is None:
            # 没指定 frame 的旧路径：按 URL 重新找（正常只会有一个视频）
            target = await find_frame(page, 10_000)
            if target is None:
                lost += 1
                if lost >= 3:
                    return {"ok": False, "err": "video frame disappeared",
                            "played": round(played, 1)}
                await asyncio.sleep(poll)
                continue
            lost = 0
        st = await state(target)
        if st is None:
            # frame 失效：先按任务点重新解析（同一个 idx，不会串到别的视频）
            again = None
            if resolve is not None:
                again = await asyncio.wait_for(resolve(), timeout=8.0)
            if again is not None:
                target = again
                st = await state(target)
            if st is None:
                if is_fin is not None and await asyncio.wait_for(is_fin(), timeout=5.0):
                    return {"ok": True, "done": True, "t": round(last_t, 1),
                            "played": round(played, 1), "stalls": stalls,
                            "elapsed": round(elapsed, 1), "quiz": dict(quiz_stats),
                            "note": "任务点已判定完成"}
                if lost_since is None:
                    lost_since = elapsed
                stalled_for = elapsed - lost_since
                if stalled_for >= relost_wait:
                    return {"ok": False, "err": "video frame lost",
                            "played": round(played, 1),
                            "waited": round(stalled_for, 1)}
                await asyncio.sleep(poll)
                continue
            # 新播放器可能从不同时间点恢复，重新建立基线。
            last_t = float(st["t"] or 0)
        lost_since = None
        if st.get("media_error"):
            return {"ok": False, "err": "media error", "played": round(played, 1),
                    "t": st["t"], "state": st}
        if st["paused"] and not st["ended"]:
            # 暂停有两种来源：弹题，或者真的卡住/被系统挂起。
            # 弹题必须先作答，否则 play() 立刻又被平台按回去，最后走成
            # media playback stalled。先问 on_quiz，答完就重置 stall 计时。
            handled = False
            if on_quiz is not None:
                quiz_stats["asked"] += 1
                try:
                    qr = await asyncio.wait_for(on_quiz(target), timeout=30.0)
                except Exception as exc:  # noqa: BLE001 作答器自己崩了不该拖垮播放
                    qr = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}
                quiz_stats["last"] = qr if isinstance(qr, dict) else {"status": str(qr)}
                if isinstance(qr, dict) and qr.get("status") in QUIZ_OK:
                    quiz_stats["ok"] += 1
                    handled = True
                    last_advance = time.monotonic()  # 弹题耗时不算"无进度"
                    stalls = max(0, stalls - 1) if stalls else 0
                    # 弹层没了要立刻把播放推起来，否则要等下一轮 poll（5 秒）
                    # 才会重播，一节下来白白多等好几分钟。
                    last_play = await ensure_playing(target, rate)
            if not handled:
                stalls += 1
                last_play = await ensure_playing(target, rate)
        elif abs(st["rate"] - rate) > 0.05:
            last_play = await ensure_playing(target, rate)
        # 只累加前进的差值；倒退（重播/换源）不计负值，也不把倒退量当成进度。
        delta = float(st["t"]) - last_t
        if delta > 0:
            played += delta
            last_advance = time.monotonic()
        last_t = float(st["t"])
        if on_tick:
            on_tick(st)
        remain = float(st["dur"] or 0) - float(st["t"] or 0)
        # `ended` 是播放器自己说的「到底了」，比 currentTime 更可信：
        # 有的源在最后一帧停在 dur-0.3 就触发 ended，currentTime 永远差一点。
        if st.get("ended") or (st["dur"] and 0 <= remain <= remain_ok):
            return {"ok": True, "done": True, "t": round(st["t"], 1),
                    "dur": round(st["dur"], 1), "played": round(played, 1),
                    "ended": bool(st.get("ended")),
                    "stalls": stalls, "elapsed": round(elapsed, 1),
                    "quiz": dict(quiz_stats)}
        idle = time.monotonic() - last_advance
        if idle >= stall_timeout:
            return {"ok": False, "err": "media playback stalled" if played else "media did not start",
                    "played": round(played, 1), "t": st["t"], "waited": round(idle, 1),
                    "quiz": dict(quiz_stats),
                    "state": st, "play_error": last_play.get("msg") or last_play.get("err")}
        await asyncio.sleep(poll)

    return {"ok": True, "done": False, "t": round(last_t, 1), "played": round(played, 1),
            "stalls": stalls, "elapsed": round(elapsed, 1), "quiz": dict(quiz_stats)}