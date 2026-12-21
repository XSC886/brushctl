"""答案来源：搜题酱自己的 AI 解题接口 + 号池换号。

为什么是这条路（实测结论，别再自己造题库）
--------------------------------------------
插件拆解出来的答案链路是：`SideBar` 模块 `bD5ER` → `solveExerciseRequest` →
`sendToBackgroundAsync({messageType: SolveExercise})` → 后台 POST
`{APICollegeHost}/dxai/submit/exercise/solve`。

关键：`APICollegeHost` 是 **https://www.daxuesoutijiang.com**，不是
`passport.daxuesoutijiang.com`。我们之前一直对着 passport 打，所以每个请求
都是 302 + nginx 404 页，误判成"网络被墙"。改用 www 后同一个 POST 直接
200 回 `{"data":{"option":"B","answer":"","isAccurate":1,...},"errNo":0}`。

额度限制
--------
一个账号每天只有有限次 AI 解题，打光后接口回
`errNo=4002 "今日AI解题次数已达上限，请明日再试"`。

**不要相信 `userinfo` 里的 `energy`**：2026-11-30 实测三个号 `energy` 全是 20，
同时它们的 `solve` 全回 4002（当日已用 14/18/23 次各不相同）—— 那是个占位值。
4002 才是唯一权威信号，所以这里必须走 `brushctl.pool.quota.pool`：一个号打到
4002 就 `release(lease, ERRNO_QUOTA)`，池里记下 `quota_exhausted_at` 并冷却到次日，
换下一个号继续答同一张卷；池子空了就抛 `NoAvailableAccount`，让任务进
blocked 而不是 failed（额度明天会回来，不算失败）。

用法
----
    answers = await solve_questions(frame, qs, course_name=..., course_ext=..., chapter=...)
    # answers: {1: 'B', 2: 'true', ...}  —— 直接喂 quiz.plan_from_letters

题面文本用 `cxdec` 解（插件自带的 Typr + 20,881 条对照表），解出来的形近错字
（襾/而、佌/位…）与插件发给后端的完全一致——插件本身就发这个，所以不要"纠正"，
纠错反而会把结果带偏（实测两遍都还是 78.4 分）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
from typing import Any, Sequence

from ..pool.quota import NoAvailableAccount, pool
from ..protocol.client import (ERRNO_NOT_LOGIN, ERRNO_QUOTA, ERRNO_RISK,
                               DxstError)
from . import cxdec

log = logging.getLogger(__name__)

# 学习通 qtype：0 单选 / 1 多选 / 2 填空 / 3 判断
QTYPE_NAME = {
    0: "单选", 1: "多选", 2: "填空", 3: "判断",
    4: "简答", 5: "名词解释", 6: "论述", 7: "计算", 8: "其他",
    9: "分录", 10: "资料", 11: "连线", 14: "完形填空", 15: "阅读理解",
}

# 接口回答案原文（而不是选项字母）的题型。漏掉的话，论述/计算题回的中文
# 长句会被 letter_of() 折成单个字母交上去。
FREE_TEXT_QTYPES = (2, 4, 5, 6, 7, 8, 9, 10, 14)

# 这些 errNo 说明"这个号今天不能用了"，换号；其它错误只放弃当前题。
ROTATE_ERRNOS = {ERRNO_QUOTA, ERRNO_RISK} | set(ERRNO_NOT_LOGIN)

# 每题之间的等待，照抄扩展 `useBrushCxExam` 里那一行：
#
#     await sleep("填空题"||"分录题"||"资料题"
#                 ? 1e4 + 1e3*Math.ceil(blankNum/5)
#                 : 5e3)
#
# 为什么必须等：接口对「连打」有反应。2026-12-10 实测自己的节奏 ——
# 11 次请求 4.1 秒发完（平均 0.37 秒一次），30 题 13 秒打完。结果是新号
# 只用了 4 次就回 4002「今日AI解题次数已达上限」，而另外三个号用了
# 149~182 次才满 —— 差 40 倍，连打本身就在烧额度/招风控。
# 按扩展的 5 秒算，30 题题约 150 秒；这是它跑了很久验证出来的节奏，别调小。
SOLVE_GAP = 5.0                 # 单选/多选/判断
SOLVE_GAP_BLANK = 10.0          # 填空/分录/资料题的起步价
SOLVE_GAP_PER_BLANK = 1.0       # 每 5 个空再加 1 秒
# 这些题型按「填空」那档计时（扩展里就是这三个 + 简答走 else 的 5 秒）
_blank_types = {2, 9, 10}


def gap_for(qtype: int | str, blank_num: int = 0) -> float:
    """按题型算「问下一题之前等多久」。

    扩展的判据是**题型字符串**（"填空题"/"分录题"/"资料题"），这里按学习通
    的题型码判，等价。`blank_num` 是这一题的空数（扩展传的是
    `i.getElementsByClassName("blankItemDiv").length`）。
    """
    try:
        qt = int(qtype)
    except (TypeError, ValueError):
        qt = -1
    if qt in _blank_types:
        return SOLVE_GAP_BLANK + SOLVE_GAP_PER_BLANK * math.ceil(max(0, blank_num) / 5)
    return SOLVE_GAP



class _Stop(Exception):
    """内部：号池空了，跳出整张卷。"""


# 题型码 → 中文（插件 `getAnswerType` / `getQuestionType` 的口径）。
# `workExcise` 这条链路后端认中文，不认数字码。
_TYPE_CN = {
    0: "单选题", 1: "多选题", 2: "填空题", 3: "判断题",
    4: "简答题", 5: "名词解释", 6: "论述题", 7: "计算题", 8: "其他题",
    9: "分录题", 10: "资料题", 11: "连线题", 14: "完形填空", 15: "阅读理解",
}


def _type_cn(qtype: int | str) -> str:
    """题型码/中文 → 中文题型名。认不出来时保守地当单选题。"""
    if isinstance(qtype, bool):
        return "单选题"
    if isinstance(qtype, int):
        return _TYPE_CN.get(qtype, "单选题")
    s = str(qtype or "").strip()
    if not s:
        return "单选题"
    if s.isdigit():
        return _TYPE_CN.get(int(s), "单选题")
    # 已经是中文（或 "单选题" 这类）就原样用
    return s


def _full_stem(stem: str, qtype_cn: str, options: Sequence[dict[str, Any]]) -> str:
    """把题干和选项拼成**一块完整题面**。

    为什么要拼：`questionText` 只有题干时，接口会把否定式题干（「哪项**不是**」）
    理解反，2026-12-11 实测两题全错；拼上选项后两题全对。详见 `payload_of` 的注释。

    处理细节：
      * 题干已带 `【单选题】` 前缀时先摘掉，避免和 `qtype_cn` 重复
      * 题干里已有的「（3.3分）」这类尾巴**保留** —— 插件也带着，实测无副作用
      * 选项按 `A. 正文` 一行一个，和插件 `li.innerText` 的形状一致
    """
    body = str(stem or "").strip()
    if body.startswith("【"):
        i = body.find("】")
        if i > 0:
            body = body[i + 1:].strip()
    lines = [f"【{qtype_cn}】{body}".strip()]
    for o in options:
        letter = str(o.get("letter") or "").strip()
        text = str(o.get("text") or "").strip()
        if not text:
            continue
        lines.append(f"{letter}. {text}" if letter else text)
    return "\n".join(lines)


def payload_of(stem: str, options: Sequence[dict[str, Any]], qtype: int | str,
               course_name: str = "", course_ext: str = "", chapter: str = "",
               question_from: str = "", llm_type: str = "",
               excise_url: str = "", iframe_index: int | None = None,
               question_text_html: str = "", history_result: str = "",
               blank_num: int = 0, raw_stem: str = "") -> dict[str, Any]:
    """按扩展 `handleSolveExercise` 的字段拼入参。options 是 [{"key":"A","value":"…"}]。

    ⚠️ **`questionText` 必须是「完整题面」**（题干 + 全部选项拼在一起），
    这是 2026-12-11 实测出来的，别再拆开。

    实测（9.5 章节测试，两题对拍，以页面「上次作答批阅结果」为辅证）：

        写法                                   命中
        题干只放题干 + options 传对象数组        0/2
        题干只放题干 + options 传字符串数组      0/2   ← 插件的另一处写法
        **完整题面 + options 字符串数组**        **2/2**

    失败案例：
      Q1「下列哪项**不是**国际社会普遍诉求？」
         A 重走战争冲突的老路 / B 求稳定 / C 促和平 / D 谋发展
         只给题干时接口回 C（促和平）—— 它把「不是」丢了，答成正确项；
         给完整题面时回 A，对了。
      Q3「世界经济的大海是回避不了的，最能体现这一观点？」
         只给题干时回 A（退回孤立小湖泊，语义相反）；完整题面回 B，对了。

    插件链路也印证：`SideBar.d70b0916.js:201134` 里
        questionText = `i.innerText`（整块题面，含题型名、分值、所有选项）
        options      = `Array.from(li).map(e => e.innerText.trim())`（字符串数组）
    我们之前把选项从题面里拆出去、又改成对象数组，等于同时改坏两处。

    `questionType` 也按插件的口径传中文（"单选题"），不要压成 "0" ——
    数字码那条路是给另一批接口用的，workExcise 这边认中文。

    参数说明（对齐 static/background/index.js 的 solveExercise 实参表）:
      qtype          int 时按学习通题型码转中文；str 时原样透传。
      question_from  取值见扩展 questionFrom 枚举：cxExam / zhsWorkExcise / video /
                     还有一大票平台名。留空时后端按通用卷面处理。
      llm_type       "" 纯文本、"img" 有图（此时调用方必须同时传 image 字节）。
      iframe_index   视频弹题在章节内容里是第几个 iframe，后端据此区分同节多题。
    """
    qtype_s = _type_cn(qtype)
    opts_flat = [f"{o.get('letter') or ''}. {o.get('text') or ''}".strip()
                 for o in options]
    body: dict[str, Any] = {
        # 完整题面：优先用 DOM 原样的整块（`raw_stem`），没有才自己拼。
        # 2026-12-11 用户手动用插件得到 1.A 2.C 3.B，与「整块题面」完全一致，
        # 而只发题干时那三题全错（1.C 2.B 3.A）。所以这里必须以整块为准。
        "questionText": (raw_stem.strip() if raw_stem.strip()
                         else _full_stem(stem, qtype_s, options)),
        "questionType": qtype_s,
        # 插件的 options 是**字符串数组**，不是对象数组
        "options": json.dumps(opts_flat, ensure_ascii=False),
        "questionFrom": question_from,
        "blankNum": int(blank_num or 0),
        "llmType": llm_type,
        "exciseUrl": excise_url,
        "chapterName": chapter,
        "courseName": course_name,
        "courseId": str(course_ext),
    }
    if question_text_html:
        body["questionTextHtml"] = question_text_html
    if history_result:
        body["historyResult"] = history_result
    if iframe_index is not None:
        body["iframeIndex"] = int(iframe_index)
    return body


def letter_of(option: Any, options: Sequence[dict[str, Any]]) -> str | None:
    """接口回的 `option` 有时是字母，有时是选项原文，有时是**多段原文**。

    实测三种形状（2026-12-11）：

      * `'B'` / `'ABD'`            → 字母，多选直接是整串
      * `'true'` / `'对'`          → 判断题
      * `'空气栓塞'`               → 单选，选项**原文**，用文本反查字母
      * `'人们看问题的视角 # 人们的身体姿态'`
                                   → **多选的多段原文**，`#` 分隔，每段一个选项

    最后那种以前整串丢给文本匹配，永远匹配不上（选项表里没有这么长的串），
    于是「接口明明给了答案却当成搜不到」。现在先按 `#` 拆开，逐段反查再把
    字母拼起来。
    """
    if option is None:
        return None
    raw = str(option).strip()
    if not raw:
        return None
    letters = {str(o.get("letter") or "").upper() for o in options if o.get("letter")}
    up = raw.upper()
    if up in ("TRUE", "FALSE"):
        return up.lower()
    if up in ("对", "√", "正确"):
        return "true"
    if up in ("错", "×", "错误"):
        return "false"
    if up and set(up) <= letters and len(up) <= len(letters):
        return up

    def norm(s: Any) -> str:
        return "".join(ch for ch in str(s) if ch.isalnum())

    # 多段原文：'A文本 # B文本' / 'A文本#B文本'。判断依据是拆完每段都能对上选项。
    # ⚠️ 只要有一段对不上就**整体放弃**，不能退回整串模糊匹配 —— 整串里含多个
    # 选项文本，相似度会随便命中其中一个，给出半截答案（B 而实际是 ABD），
    # 交上去必错且很难查。宁可返回 None 让它进「缺答案」。
    if "#" in raw:
        parts = [x.strip() for x in raw.split("#") if x.strip()]
        if len(parts) > 1:
            got = [one_of(p, options) for p in parts]
            if all(got):
                return "".join(sorted(set(got)))  # type: ignore[arg-type]
            return None

    single = one_of(raw, options)
    if single:
        return single
    tgt = norm(raw)
    if not tgt:
        return None
    # 相似度兜底：字体解码有个别形近字错（本位/复本位、而/襾），接口回的原文与
    # 选项只差一两个字，精确与包含都会漏。取最像的那个选项，低于阈值就宁可
    # 返回 None（不猜）。
    from difflib import SequenceMatcher

    best, best_r = None, 0.0
    for o in options:
        txt = norm(o.get("text"))
        if len(txt) < 4 or len(tgt) < 4:
            continue
        r = SequenceMatcher(None, txt, tgt).ratio()
        if r > best_r:
            best, best_r = o, r
    if best is not None and best_r >= 0.62:
        return str(best.get("letter") or "").upper() or None
    if len(tgt) == 1 and tgt in letters:
        return tgt
    return None


def one_of(raw: Any, options: Sequence[dict[str, Any]]) -> str | None:
    """把**一段**文本反查成选项字母（精确 → 包含）。匹配不上返回 None。"""
    anchor = str(raw or "").strip()
    if not anchor:
        return None

    def norm(s: Any) -> str:
        return "".join(ch for ch in str(s) if ch.isalnum())

    tgt = norm(anchor)
    if not tgt:
        return None
    for o in options:
        if norm(o.get("text")) == tgt:
            return str(o.get("letter") or "").upper() or None
    for o in options:  # 选项里带「以上都对」这类尾巴时用包含关系
        txt = norm(o.get("text"))
        if txt and (txt in tgt or tgt in txt):
            return str(o.get("letter") or "").upper() or None
    return None


async def decode_all(frame, qs: Sequence[Any]) -> tuple[list[str], list[list[dict[str, Any]]]]:
    """一次性解码所有题干与选项（cxdec 每次都要注入脚本，合并成两次调用）。"""
    stems = await cxdec.decode_texts(frame, [q.stem for q in qs])
    flat = [str(o.get("text") or "") for q in qs for o in q.options]
    dec = await cxdec.decode_texts(frame, flat) if flat else []
    out: list[list[dict[str, Any]]] = []
    i = 0
    for q in qs:
        row = []
        for o in q.options:
            row.append({"letter": o.get("letter"), "text": dec[i] if i < len(dec) else o.get("text")})
            i += 1
        out.append(row)
    return stems, out


async def solve_questions(frame, qs: Sequence[Any], course_name: str = "",
                          course_ext: str = "", chapter: str = "",
                          max_rotate: int = 5, out: dict[str, Any] | None = None,
                          known: dict[int, str] | None = None,
                          on_log=None,
                          images: dict[int, bytes] | None = None,
                          overrides: dict[int, dict[str, Any]] | None = None,
                          plain_text_qtypes: Sequence[int] = FREE_TEXT_QTYPES,
                          gap_scale: float = 1.0,
                          ) -> dict[int, str]:
    """逐题问插件后端，返回 {题号: 答案}。

    契约（改之前先读）：
      * 号池空了 / 所有号都打光 —— **抛 `NoAvailableAccount`**，让上层把章节测验
        降级成「存草稿、不交卷」。**抛异常的契约必须与 docstring 一致**，
        否则调用方的 `except DxstError` 接不住。
      * 只要已答出哪怕一题，就正常返回那部分，不抛。
      * 每个借出的 lease 都会被归还，且带真实 errno —— 一律按 0 归还等于把
        「借了没答成」算成一次成功消耗。

    `images`：{题号: JPEG 字节}。有图就置 llmType="img" 并走 multipart（见
      protocol/client.py 的 solve_exercise(image=...)）。**这是图片题唯一的通道**。
    `overrides`：{题号: 额外字段}，合并进 payload_of 的结果。视频弹题那条链路
      的题干/选项/题型不是从 quiz.Question 来的，用它把 questionFrom="video"、
      iframeIndex、questionType 等按题塞进去。
    `plain_text_qtypes`：这些题型接口回的是答案原文而不是选项字母。
    `gap_scale`：这次任务把间隔打几折。默认 1.0 = 扩展原速（5 秒 / 10 秒起）。
      只有调试/离线测才该调小 —— **线上别动**，连打会烧额度（见 SOLVE_GAP 注释）。
      传 0 就完全不等（给单测用）。
    """
    if not qs:
        return {}
    images = images or {}
    overrides = overrides or {}
    # overrides 已经把题干/选项全给定时（视频弹题、截图搜题这类没有
    # quiz.Question 结构的场景），没必要再往页面里注入一次 cxdec 解码。
    need_decode = not all("questionText" in (overrides.get(i) or {})
                          for i in range(1, len(qs) + 1))
    if need_decode:
        stems, opts = await decode_all(frame, qs)
        if out is not None:
            out["stems_dec"] = stems  # 交卷后拿成绩页明文对齐，喂 cxfix 学错字纠正
    else:
        stems, opts = [], []
    given = {int(k): v for k, v in (known or {}).items() if v}
    answers: dict[int, str] = dict(given)
    lease = None
    rotates = 0
    stop_reason = ""
    last_errno = 0

    def say(msg: str) -> None:
        log.info(msg)
        if on_log:
            on_log(msg)

    async def pace(qtype: int | str, blank_num: int = 0) -> None:
        """每发完一次请求就等一会儿，节奏照抄扩展（见模块里的 SOLVE_GAP）。"""
        wait = gap_for(qtype, blank_num) * max(0.0, float(gap_scale))
        if wait > 0:
            await asyncio.sleep(wait)

    try:
        for n, q in enumerate(qs, 1):
            if n in given:  # 题库已经有答案，不发请求（省额度）
                continue
            ov = overrides.get(n) or {}
            qtype = ov.get("questionType", getattr(q, "qtype", 0))
            # stems 可能是空的（need_decode=False 的纯 overrides 场景），
            # 这时只能靠 ov["questionText"]；两样都没有就是调用方搞错了。
            if "questionText" in ov:
                stem = ov["questionText"]
            elif stems and len(stems) >= n:
                stem = stems[n - 1]
            else:
                stem = str(getattr(q, "stem", "") or "")
            # `raw` 是整块题面的原文（题号 + 题型 + 分值 + 全部选项），
            # 插件的 `workExcise` 就是拿它当 `questionText` 发出去的。
            # 只发题干时接口会把否定式题干理解反（Q1「哪项不是」答成 C），
            # 发整块才对 —— 详见 `payload_of` 的注释。
            raw = str(getattr(q, "raw", "") or "")
            opt_pairs = ov.get("options")
            if opt_pairs is not None:
                # overrides 直接给 [{"key","value"}]，绕过 decode_all 的选项表
                row = [{"letter": str(o.get("key") or o.get("letter") or ""),
                        "text": str(o.get("value") or o.get("text") or "")}
                       for o in opt_pairs]
                opts_row = row
            elif opts and len(opts) >= n:
                opts_row = opts[n - 1]
            else:
                opts_row = list(getattr(q, "options", []) or [])
            payload = payload_of(
                stem, opts_row, qtype,
                course_name=ov.get("courseName", course_name),
                course_ext=ov.get("courseId", course_ext),
                chapter=ov.get("chapterName", chapter),
                question_from=ov.get("questionFrom", ""),
                llm_type=ov.get("llmType", ""),
                excise_url=ov.get("exciseUrl", ""),
                iframe_index=ov.get("iframeIndex"),
                question_text_html=ov.get("questionTextHtml", ""),
                history_result=ov.get("historyResult", ""),
                blank_num=ov.get("blankNum", 0),
                # 整块题面优先：接口需要看到选项才能判否定式题干。
                # `raw` 为空（视频弹题等没有 DOM 节点的场景）时退回 `stem`。
                raw_stem=raw,
            )
            img = images.get(n)
            if img:
                payload["llmType"] = payload.get("llmType") or "img"
            while True:
                if lease is None:
                    try:
                        lease = pool.acquire()
                    except NoAvailableAccount:
                        stop_reason = "号池没有可用账号（额度全部打光或都在冷却）"
                        raise _Stop(stop_reason) from None
                try:
                    res = await asyncio.to_thread(lease.client().solve_exercise,
                                                  payload, img)
                except Exception as exc:  # noqa: BLE001 网络抖动按"这题没答"处理
                    last_errno = -1
                    stop_reason = f"请求异常 {type(exc).__name__}: {exc}"
                    pool.release(lease, -1)
                    lease = None
                    break
                if res.ok:
                    raw = res.data.get("option")
                    qi = getattr(q, "qtype", qtype)
                    if isinstance(qi, int) and qi in tuple(plain_text_qtypes):
                        # 填空/简答/论述：接口回的 option 就是答案文本，不是字母，
                        # 不能过 letter_of()（无选项可匹配 → None → 答案整条丢掉）。
                        letter = str(raw or "").strip()[:200] or None
                        if letter:
                            answers[n] = letter
                            say(f"Q{n} {QTYPE_NAME.get(qi, qi)} → {letter[:20]}")
                        else:
                            say(f"Q{n} 接口没给填空答案（option={raw!r}）")
                    else:
                        letter = letter_of(raw, opts_row)
                        if letter:
                            answers[n] = letter
                            say(f"Q{n} {QTYPE_NAME.get(qi, qi)} → {letter}")
                        else:
                            say(f"Q{n} 接口没给可用答案（option={raw!r}）")
                    pool.release(lease, 0)
                    last_errno = 0
                    lease = None
                    await pace(qi, ov.get("blankNum", 0) or 0)
                    break
                if res.errno in ROTATE_ERRNOS and rotates < max_rotate:
                    say(f"Q{n} 号 {lease.label} 回 errNo={res.errno}，换号重问")
                    pool.release(lease, res.errno)
                    lease = None
                    rotates += 1
                    # 换号重问同一题也要隔一下：立即换号再打，等于把同一个
                    # 节奏踩两次，反而更容易把新号也打进风控。
                    await pace(qtype, ov.get("blankNum", 0) or 0)
                    continue
                last_errno = res.errno
                stop_reason = f"errNo={res.errno} {res.data.get('errstr') or res.raw}"
                say(f"Q{n} 放弃：{stop_reason}")
                pool.release(lease, res.errno)
                lease = None
                await pace(qtype, ov.get("blankNum", 0) or 0)
                break
    except _Stop as exc:
        say(f"停止答题：{exc}")
    finally:
        if lease is not None:
            pool.release(lease, last_errno or -1)

    if stop_reason and not answers:
        if last_errno in ROTATE_ERRNOS or last_errno == 0:
            raise NoAvailableAccount(stop_reason)
        raise DxstError(last_errno, stop_reason)
    return answers
