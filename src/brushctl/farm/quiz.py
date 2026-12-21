"""学习通「章节测验 / 作业」答题页操作层。

页面结构（2026 版）：
- 测验任务点是章节 cards 里的一个 `.ans-attach-ct`，其 iframe src 含 `ananas/modules/work`；
- 真正答题页在更内层 frame：`mooc-ans/work/doHomeWorkNew?...&workAnswerId=..&workId=..`；
- 每题一个 `.singleQuesId[data=qid]` > `.TiMu[data=qtype]`，题型码见 QTYPE_NAME；
- 选项是 `li[qid="qid"]`，里面的 `span.num_option.choice<qid>[data="A"]`（判断是 `data="true"/"false"`），
  点 li 会走 `addChoice(this)` 把答案写进隐藏域 `input#answer<qid>`；
- 题干与选项文字被 `font-cxsecret` 字体混淆，用 `cxdec`（md5 字形查表）解码；
- 提交：`.btnSubmit` → 弹 `#confirmSubWin`（确定按钮 `#popok`）；暂存：`.btnSave` / `#tempsave`。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field


# 题型码照抄搜题酱扩展的 getQuestionType()：0 单选 1 多选 2 填空 3 判断
# 4 简答 5 名词解释 6 论述 7 计算 8 其他 9 分录 10 资料 11 连线
# 14 完形填空 15 阅读理解（综合题）。
# 只认 0-3 时，简答/论述会落到 else 分支当选择题处理，答案被 letter_of()
# 压成单个字母，交上去必错。按扩展的口径分三类：
QTYPE_NAME = {
    0: "单选", 1: "多选", 2: "填空", 3: "判断",
    4: "简答", 5: "名词解释", 6: "论述", 7: "计算", 8: "其他",
    9: "分录", 10: "资料", 11: "连线", 14: "完形填空", 15: "阅读理解",
}

# 自由文本题型：接口回的是答案原文，不能过 letter_of() 映射成选项字母。
FREE_TEXT_QTYPES = (2, 4, 5, 6, 7, 8, 9, 10, 14)


PARSE_JS = r"""() => {
  const norm = s => (s || '').replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').trim();
  return [...document.querySelectorAll('.singleQuesId')].map(node => {
    const qid = node.getAttribute('data') || (node.id || '').replace('question', '');
    const ti = node.querySelector('.TiMu');
    const qtype = parseInt(ti ? ti.getAttribute('data') : '0', 10);
    const titleEl = node.querySelector('.Zy_TItle .font-cxsecret') || node.querySelector('.Zy_TItle');
    const stem = norm(titleEl ? titleEl.innerText : '');
    // 单选题选项是 `.num_option`，多选题是 `.num_option_dx`（实测 2026 版）。
    // 只认前者会让多选的 letter 全空 → letter_of() 拿不到字母 → 多选永远填不上。
    const OPT = '.num_option, .num_option_dx';
    const opts = [...node.querySelectorAll('li[qid]')].map(li => {
      const sp = li.querySelector(OPT);
      const a = li.querySelector('a.after');
      return {
        data: sp ? (sp.getAttribute('data') || '') : '',
        letter: sp ? norm(sp.innerText) : '',
        text: norm(a ? a.innerText : li.innerText),
      };
    });
    const inp = node.querySelector('input[id^=answer]:not([id^=answertype])');
    const area = node.querySelector('textarea');
    // `raw`：整块题目的 innerText 原样（含题号「1」、题型「【单选题】」、分值、
    // 全部选项、以及「上次作答批阅结果：」那一行）。插件的 `workExcise` 链路
    // 就是把这个**原封不动**当 `questionText` 发出去的
    // （见 SideBar.d70b0916.js:201132 与 201156）。
    //
    // 2026-12-11 实测：只发题干时，接口会把否定式题干（「哪项**不是**」）理解反，
    // Q1 回 C 而正确答案是 A；照插件发整块后回 A，和用户手动用插件得到的答案一致。
    let raw = '';
    try { raw = norm(node.innerText); } catch (e) { raw = stem; }
    return {qid, qtype, stem, opts, raw,
            value: inp ? inp.value : (area ? area.value : ''),
            has_area: !!area};
  });
}"""

FILL_JS = r"""(plan) => {
  const out = [];
  const valOf = node => {
    const inp = node.querySelector('input[id^=answer]:not([id^=answertype])');
    return inp ? inp.value : '';
  };
  const OPT = '.num_option, .num_option_dx';
  const spanOf = li => li.querySelector(OPT);
  const dataOf = li => { const s = spanOf(li); return s ? (s.getAttribute('data') || '') : ''; };
  const shownOf = li => { const s = spanOf(li); return s ? (s.innerText || '').trim() : ''; };
  // ⚠️ 选项顺序是**打乱**的：`data` 才是真实选项号，页面显示字母永远 A/B/C/D。
  // 实测 7.5 章节测试 30/30 题全打乱，第 1 题是
  //     li[0] data='C' 显示'A' / li[1] data='B' 显示'B'
  //     li[2] data='D' 显示'C' / li[3] data='A' 显示'D'
  // 接口回的 `option` 是**显示字母**（插件的 options 入参就是 li.innerText，
  // 回填也是按 innerText 首字母找 li）。所以这里必须按显示字母匹配；
  // 按 data 匹配会点到另一个选项（7.5 就这么点了 29 题，得 96.7）。
  //
  // 点完之后隐藏域 `input#answer<qid>` 存的是**被点中那个 li 的 data**，
  // 所以校验的 `expect` 取 data，不能取显示字母。
  const byShown = (node, ch) => [...node.querySelectorAll('li[qid]')]
      .find(l => shownOf(l).toUpperCase() === String(ch).toUpperCase());
  // 判断题没有字母：显示是 A/B（对/错），data 是 'true'/'false'。
  // 答案串就是 true/false，只能按 data 匹配。
  const byData = (node, ch) => [...node.querySelectorAll('li[qid]')]
      .find(l => dataOf(l).toLowerCase() === String(ch).toLowerCase());
  for (const [qid, ans] of Object.entries(plan)) {
    const node = document.querySelector('.singleQuesId[data="' + qid + '"]');
    if (!node) { out.push({qid, ok: false, why: 'no node'}); continue; }
    const want = String(ans);                 // 'B' / 'ABD' / 判断题的 'true'/'false'
    // 判断题的 true/false 也是「多个字母」，不能被下面的多选正则吃掉 ——
    // 一旦按多选展开成 ['T','R','U','E'] 就永远匹配落空，
    // 隐藏域留空 → 交卷时弹「您还有未做完的 判断题」→ 整卷提交失败（实测 8.5 节）。
    const isBool = /^(true|false)$/i.test(want);
    // 多选题一次要勾多个：接口回的是 'ABCD' 这种整串，不能当单个选项去匹配。
    const multi = !isBool && /^[A-Za-z]{2,}$/.test(want);
    const picks = isBool ? [want.toLowerCase()]
                 : (multi ? [...want.toUpperCase()] : [want.toUpperCase()]);
    const targets = [];
    for (const ch of picks) {
      const li = isBool ? byData(node, ch) : byShown(node, ch);
      if (!li) { targets.length = 0; break; }
      targets.push({li, ch, expect: dataOf(li) || ch});
    }
    if (!targets.length) { out.push({qid, ok: false, why: 'no option ' + want}); continue; }
    if (multi) {
      // 勾选状态挂在 `.num_option_dx` 的 class 上（勾上加 `check_answer_dx`），
      // li 自己是 `before-after-checkbox`，看 li 的 className 永远判成未勾 →
      // 会重复点一次把已勾的取消掉（实测 hidden 域从 AB 变回空）。
      // 校验用「被点中这些 li 的 data 串」和隐藏域比，不能拿显示字母比。
      const expectAll = targets.map(t => t.expect).sort().join('');
      let changed = 0;
      for (const t of targets) {
        const sp = spanOf(t.li);
        const on = !!(sp && sp.classList.contains('check_answer_dx'));
        if (!on) { t.li.click(); changed++; }
      }
      const curAll = (valOf(node) || '').toUpperCase().split('').sort().join('');
      out.push({qid, ok: curAll === expectAll, value: valOf(node),
                expect: expectAll, changed});
      continue;
    }
    const t0 = targets[0];
    let cur = valOf(node);
    if (cur === t0.expect) { out.push({qid, ok: true, skipped: true, value: cur}); continue; }
    for (let i = 0; i < 3 && valOf(node) !== t0.expect; i++) t0.li.click();
    cur = valOf(node);
    out.push({qid, ok: cur === t0.expect, value: cur, expect: t0.expect});
  }
  return out;
}"""

TEXT_JS = r"""(plan) => {
  const out = [];
  for (const [qid, txt] of Object.entries(plan)) {
    const node = document.querySelector('.singleQuesId[data="' + qid + '"]');
    if (!node) { out.push({qid, ok: false}); continue; }
    const area = node.querySelector('textarea') ||
        node.querySelector('input[id^=answer]:not([id^=answertype])');
    if (!area) { out.push({qid, ok: false, why: 'no input'}); continue; }
    area.value = txt;
    area.dispatchEvent(new Event('input', {bubbles: true}));
    area.dispatchEvent(new Event('change', {bubbles: true}));
    out.push({qid, ok: true, value: area.value});
  }
  return out;
}"""

RESULT_JS = r"""() => {
  // 成绩页刚导航过来时 document.body 还可能是 null（脚本跑在 body 出现之前），
  // 直接读 document.body.innerText 会抛
  // `TypeError: Cannot read properties of null (reading 'innerText')`。
  const body = document.body || document.documentElement;
  const txt = ((body && body.innerText) || '').replace(/\u00a0/g, ' ').replace(/[ \t]+/g, ' ');
  const flat = txt.replace(/\s+/g, ' ');
  const mScore = flat.match(/最终成绩\s*([\d.]+)\s*分/) || flat.match(/本次成绩\s*([\d.]+)\s*分/)
      || flat.match(/得分[:：]\s*([\d.]+)/);
  // 卷面满分：「满分: 100.0」。没有它就没法算得分率 —— 而「每题 3.3 分」
  // 这种数字是**单题满分**，不是得分（实测 30 题卷：满分 100、每题标 3.3、
  // 3.3×30=99≠100，说明那是该题的分值上限）。
  const mFull = flat.match(/满分[:：]?\s*([\d.]+)/);
  const mCount = flat.match(/题量[:：]?\s*(\d+)/);
  const mTimes = flat.match(/第\s*(\d+)\s*次作答/);
  const mLeft = flat.match(/重做\s*\(?剩余\s*(\d+)\s*次/);
  const done = /已完成/.test(flat.slice(0, 80)) || /最终成绩/.test(flat);
  // 每题的「最高可能得分」：题目区外的 `.score`/「(N分)」标记决定。
  // 判「这题答对了没有」不能只看 `mine === right` —— 答对时超星**不显示**
  // 「正确答案」那一行（right=null），必须靠分数。而分数要跟这题的满分比，
  // 不能跟 100 比（不同题分值不一样）。
  const fullOf = (t) => {
    const m = t.match(/[（(]\s*([\d.]+)\s*分\s*[）)]/);
    if (m) return Number(m[1]);
    const m2 = t.match(/满分[:：]?\s*([\d.]+)/);
    return m2 ? Number(m2[1]) : null;
  };
  // 选项原文：成绩页把题干和 A、B、C、D 正文都摊在题块里。
  // 这是「按文字入库」的唯一可靠来源 —— 字母会随选项顺序变，文字不会。
  const optsOf = (t) => {
    const out = [];
    const re = /([A-H])\s*[、.．]\s*([^A-H]{1,120}?)(?=\s+[A-H]\s*[、.．]|\s*我的答案|\s*正确答案|$)/g;
    let m;
    while ((m = re.exec(t)) !== null) {
      const text = (m[2] || '').trim();
      if (text) out.push({letter: m[1], text: text});
    }
    return out;
  };
  const items = [...document.querySelectorAll('.TiMu, .questionLi, .mark_item')]
      .map((e, i) => {
        const t = (e.innerText || '').replace(/\s+/g, ' ');
        const mine = t.match(/我的答案[:：]\s*([^\s,;]{0,40})/);
        const right = t.match(/正确答案[:：]\s*([^\s,;]{0,40})/);
        const got = t.match(/([\d.]+)\s*分/);
        const kind = (t.match(/【(单选题|多选题|判断题|填空题|简答题|论述题)】/) || [])[1] || null;
        // 题干 = 去掉题号/题型标记后，到第一个选项（A、 / A.）之前的部分
        let stem = t.replace(/^\s*\d+\s*/, '').replace(/【[^】]{1,8}】/, '').trim();
        const cut = stem.search(/A[、.．]\s/);
        if (cut > 4) stem = stem.slice(0, cut);
        const opts = optsOf(t);
        // ★ 判对错只看这个：成绩页给每题挂一个 `.CorrectOrNot` 容器，
        //   里面的图标 class 就是结论 ——
        //     marking_dui  = 答对（打勾）
        //     marking_cuo  = 答错（打叉）
        //     marking_ban  = 半对（多选漏选，部分得分）
        //   没有图标 = 错/未判。实测 30 题卷：21 个 dui、1 个 cuo、
        //   8 个没有标记 —— 与「卷面 96.7」对得上。
        //   ⚠️ 不要用分数判对错：页面上那个 `3.3分` / `3.4分` 是**该题分值**，
        //   答对答错都这么显示（3.3×10+3.4×10 ≠ 100 就是证明）。
        const markEl = e.querySelector('.CorrectOrNot');
        const dui = !!(markEl && markEl.querySelector('.marking_dui'));
        const cuo = !!(markEl && markEl.querySelector('.marking_cuo'));
        const ban = !!(markEl && markEl.querySelector('.marking_ban'));
        return {no: i + 1, mine: mine ? mine[1] : null,
                right: right ? right[1] : null, score: got ? got[1] : null,
                kind: kind, stem: stem.slice(0, 300), opts: opts,
                correct: dui && !cuo && !ban,
                half: ban,
                wrong: cuo,
                marked: !!(markEl && (dui || cuo || ban)),
                full: fullOf(t.replace(/^.*?分\s*/, '')),
                raw: t.slice(0, 400)};
      });
  return {score: mScore ? mScore[1] : null, times: mTimes ? mTimes[1] : null,
          left: mLeft ? mLeft[1] : null, done, items, head: flat.slice(0, 200),
          paper_full: mFull ? mFull[1] : null,
          paper_count: mCount ? mCount[1] : null,
          url: location.href};
}"""


ATTEMPT_JS = r"""() => {
  // 答题页自己会不会告诉我们「还能交几次」？
  // 依次试：全局变量 → 页头提示文本。
  // 超星没有公开的「剩余重做次数」字段，交之前拿不到就返回 null，
  // 由调用方决定要不要冒险（默认不冒险）。
  const nums = v => (typeof v === 'number' && isFinite(v)) ? v : null;
  const g = (k) => { try { return window[k]; } catch (e) { return undefined; } };
  const used = nums(Number(g('submitTimes'))) ?? nums(Number(g('usedSubmitChance')))
            ?? nums(Number(g('submitCount')));
  const limit = nums(Number(g('workTimes'))) ?? nums(Number(g('answerTimes')))
             ?? nums(Number(g('allowTimes'))) ?? nums(Number(g('attemptLimit')))
             ?? nums(Number(g('attempt_limit')));
  let left = null, source = null;
  if (limit !== null && used !== null && limit > 0) {
    left = Math.max(0, limit - used); source = 'globals';
  }
  const body = document.body || document.documentElement;
  const txt = ((body && body.innerText) || '').replace(/\s+/g, ' ');
  if (left === null) {
    const m = txt.match(/(?:剩余|还可|可重做)\s*(\d+)\s*次/);
    if (m) { left = parseInt(m[1], 10); source = 'text-left'; }
  }
  // 「只能提交一次 / 仅可提交一次」是硬禁止：任何情况下都不许试交
  const once = /只(?:能|可|允许)提交\s*(?:一|1)\s*次|仅可提交\s*(?:一|1)\s*次|只能作答\s*(?:一|1)\s*次/.test(txt);
  const hasRedo = !!([...document.querySelectorAll('a,button,span')]
      .find(e => /重做/.test(e.innerText || '')));
  return {left, used, limit, source, once, hasRedo,
          head: txt.slice(0, 200)};
}"""


async def read_result(frame, retries: int = 4, wait_ms: int = 700) -> dict:
    """读成绩页（或答题页）的分数/题面。

    为什么不能直接 `frame.evaluate(RESULT_JS)`：测验点开后成绩页 frame 是**先挂上、
    后加载**的，`evaluate` 可能跑在 `document.body` 还没建立的那一瞬间，浏览器抛
    `TypeError: Cannot read properties of null (reading 'innerText')`（读的是
    `document.body.innerText`）。这里先等 body 有内容，读不到就退避重试。

    frame 已 detach（`Frame was detached` / `Target closed`）时直接返回空 dict，
    交给调用方按"没读到成绩"处理。
    """
    last = None
    for i in range(max(1, retries)):
        try:
            await frame.wait_for_selector("body", timeout=wait_ms * 2)
        except Exception:  # noqa: BLE001
            pass
        try:
            out = await frame.evaluate(RESULT_JS)
            if out and (out.get("score") or out.get("items") or out.get("head")):
                return out
            last = out or {}
        except Exception as exc:  # noqa: BLE001
            last = {"error": f"{type(exc).__name__}: {exc}"}
        await asyncio.sleep(wait_ms / 1000)
    return last or {}


async def attempt_left(frame) -> dict:
    """交卷前先问一句：这张卷子还允许交几次？

    为什么要单独查：`quiz_probe_first`（缺答案先试交换正确答案）只有在
    **交完之后还能重做一次**时才有意义 —— 只能交一次的章节测验，试交就等于
    把这张卷子锁死在低分上。

    返回 `{"left": int|None, "once": bool, "hasRedo": bool, "why": str}`：
    - `left`  明确的剩余次数（None = 页面没说，拿不到）
    - `once`  页面写了「只能提交一次 / 仅可提交一次」→ 硬禁止
    - `hasRedo` 页面上有没有「重做」入口
    """
    try:
        raw = await frame.evaluate(ATTEMPT_JS) or {}
    except Exception as exc:  # noqa: BLE001  拿不到就当没证据，交给调用方保守处理
        return {"left": None, "once": False, "hasRedo": False,
                "why": f"{type(exc).__name__}: {exc}"}
    left = raw.get("left")
    try:
        left = int(left) if left is not None else None
    except (TypeError, ValueError):
        left = None
    out = {"left": left, "once": bool(raw.get("once")),
           "hasRedo": bool(raw.get("hasRedo")),
           "used": raw.get("used"), "limit": raw.get("limit"),
           "source": raw.get("source"), "why": ""}
    if out["once"]:
        out["why"] = "页面写明只能提交一次"
    elif left is not None:
        out["why"] = f"页面报剩余 {left} 次"
    elif out["hasRedo"]:
        out["why"] = "页面有「重做」入口，但没报剩余次数"
    else:
        out["why"] = "页面没有重做入口，也没报剩余次数"
    return out


async def submit(frame, page=None) -> dict:
    """交卷。

    页面事实（2026-11-29 实测）：
    - `.btnSubmit` 的 onclick = `btnBlueSubmit()` → GET `/work/validate` 拿到 status=3 →
      `toadd(['',''])` 设置隐藏域 `#enc` / `#answerwqbid` / `#pyFlag` 等 →
      `workPop(“确认提交？”)` 弹确认框 → 点「提交」走 `submitCheckTimes()` → `form1submit()`
      → `confirmSubmitWork()` 把 `form1` POST 给 `form1.action`（`addStudentWorkNewWeb?...`）。
    - 跳过 UI 直接 `confirmSubmitWork()` 会因为隐藏域没准备，被服务端以
      `{"msg":"无效的参数：code-1！","status":false}` 拒掉。所以必须先 `toadd`。
    - 成功响应：`{"msg":"success!","stuStatus":4,"url":"/mooc-ans/api/work?...submit=true..."}`，
      随后页面跳到 `selectWorkQuestionYiPiYue` 成绩页。
    """
    dialogs: list[str] = []
    if frame is None and page is not None:
        frame = await find_work_frame(page)
    if frame is None:
        return {"ok": False, "why": "找不到答题 frame"}

    # 监听器必须自己摘掉：同一个槽位连交十几次卷，回调会叠加，
    # confirm 弹窗被多个回调同时 accept，报
    #   Error: Dialog.accept: Cannot accept dialog which is already handled!
    _dialog_tasks: set[asyncio.Task] = set()
    _resp_tasks: set[asyncio.Task] = set()

    async def _accept(d) -> None:  # noqa: ANN001
        try:
            await d.accept()
        except Exception:  # noqa: BLE001  弹窗已经被别的路径处理掉了，正常
            pass

    def _on_dialog(d) -> None:  # noqa: ANN001
        # 只记一次：同一个弹窗会被多个页面级监听器看到（我们这里只有一个）
        dialogs.append(d.message)
        t = asyncio.create_task(_accept(d))
        _dialog_tasks.add(t)
        t.add_done_callback(_dialog_tasks.discard)

    posts: list[dict] = []

    async def _watch(resp) -> None:  # noqa: ANN001
        if "addStudentWork" not in resp.url:
            return
        try:
            posts.append({"status": resp.status, "body": (await resp.text())[:400]})
        except Exception:  # noqa: BLE001
            pass

    def _on_response(resp) -> None:  # noqa: ANN001
        if "addStudentWork" not in resp.url:
            return
        t = asyncio.create_task(_watch(resp))
        _resp_tasks.add(t)
        t.add_done_callback(_resp_tasks.discard)

    if page is not None:
        page.on("dialog", _on_dialog)
        page.on("response", _on_response)

    try:
        try:
            # 交卷动作照抄插件（SideBar 里 H 函数）：
            #   1. `.btnSubmit.workBtnIndex` 去 href 再 click，避免 a 标签跳转；
            #   2. 等 `#workpop`（顶层 studentstudy 文档里的 maskDiv）变 block；
            #   3. 读 `#popcontent`：含「未做完」点 `#popno` 中止，否则点 `#popok` 提交。
            # 直接调 toadd() + submitCheckTimes() 会跳过 /work/validate（拿 enc）
            # 和 version() 追加的 `ua=pc&formType=post&saveStatus=1&version=1`，
            # 服务端一律回 {"msg":"作业提交失败！","status":false}。
            await frame.evaluate("""() => {
                try { window.reqLimit = 30; window.submitLock = 0; } catch (e) {}
            }""")
            clicked = await frame.evaluate("""() => {
                const b = document.querySelector('.btnSubmit.workBtnIndex')
                    || document.querySelector('.btnSubmit');
                if (!b) return false;
                b.removeAttribute('href');
                b.click();
                return true;
            }""")
            if not clicked:
                raise RuntimeError("找不到 .btnSubmit.workBtnIndex 提交按钮")
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "why": f"{type(exc).__name__}: {exc}", "dialogs": dialogs}

        # 等确认弹层出现并点掉它（照 waitForPopupDisplay + popok/popno）
        popup = ""
        if page is not None:
            for _ in range(40):          # 100ms 一次，最多 4 秒
                for f in list(page.frames):
                    try:
                        got = await f.evaluate("""() => {
                            const w = document.getElementById('workpop');
                            if (!w) return null;
                            const cs = getComputedStyle(w);
                            if (cs.display === 'none' || cs.visibility === 'hidden') return null;
                            return document.getElementById('popcontent')?.innerText || '';
                        }""")
                    except Exception:  # noqa: BLE001
                        got = None
                    if got is not None:
                        popup = got
                        break
                if popup:
                    break
                await asyncio.sleep(0.1)
            if not popup:
                dialogs.append("未检测到提交结果弹窗")
            elif "未做完" in popup or "未达到及格线" in popup:
                # 插件在这一支是点 popno 中止（未做完）或点 popno 后重做
                # （未达到及格线）。这里统一中止：交给上层决定要不要重做。
                for f in list(page.frames):
                    try:
                        await f.evaluate("""() => {
                            const b = document.getElementById('popno');
                            if (b) { b.removeAttribute('href'); b.click(); }
                        }""")
                        break
                    except Exception:  # noqa: BLE001
                        continue
                return {"ok": False, "why": popup, "popup": popup, "dialogs": dialogs}
            else:
                for f in list(page.frames):
                    try:
                        hit = await f.evaluate("""() => {
                            const b = document.getElementById('popok');
                            if (!b) return false;
                            b.removeAttribute('href');
                            b.click();
                            return true;
                        }""")
                    except Exception:  # noqa: BLE001
                        hit = False
                    if hit:
                        break
        for _ in range(24):
            await asyncio.sleep(0.7)
            if posts:
                break
        await asyncio.sleep(2.5)
        server = posts[-1] if posts else {}
        body = (server.get("body") or "")
        # 判定「交上去了没有」不能只靠 `"success" in body`：
        #   * 响应体被截断到 400 字符时，`success!` 可能刚好被切掉；
        #   * 有些卷子交完直接跳成绩页，`addStudentWork` 的响应根本没被抓到。
        # 这两种情况下卷子其实已经交了，旧逻辑会判 ok=False，上层当成「没交」
        # 又去重做，白烧一次提交机会。所以三条任一成立就算成功：
        #   1. 响应里有 success；
        #   2. 响应是 200 且明确不是失败文案；
        #   3. 后面读到了成绩/题目快照（说明已经在成绩页）。
        ok = "success" in body
        if not ok and posts and int(server.get("status") or 0) == 200:
            ok = not any(x in body for x in ("false", "失败", "无效的参数", "code-1"))
        out = {"ok": ok, "server": server, "dialogs": dialogs}
        if page is not None:
            # 交卷后 work iframe 会导航到成绩页（selectWorkQuestion /
            # api/work?…submit=true），要等它真的跳过去再读。`read_result`
            # 拿不到分时返回含 score: None 的字典，所以不能用
            # `if "score" not in out` 判断（update 过一次就再也不会走 doHomeWork 兜底）。
            for _ in range(10):
                f = _result_frame(page)
                if f is not None:
                    try:
                        got = await read_result(f)
                    except Exception:  # noqa: BLE001
                        got = {}
                    if got.get("score") is not None or got.get("items"):
                        out.update(got)
                        out["frames"] = f.url
                        out["ok"] = True      # 进了成绩页 = 卷子确实交上去了
                        break
                await asyncio.sleep(0.5)
            if out.get("score") is None and not out.get("items"):
                # 还没拿到分：有些卷子交完停在 doHomeWork 上就地刷新
                # （新式 `/mooc-ans/api/work?api=1` 也属于这一类，一起认）
                for f in page.frames:
                    u = (f.url or "").lower()
                    if "dohomework" in u or "dowork" in u or (
                            "/api/work" in u and "submit=true" not in u):
                        try:
                            got = await read_result(f)
                        except Exception:  # noqa: BLE001
                            continue
                        if got.get("score") is not None or got.get("items"):
                            out.update(got)
                            out["frames"] = f.url
                            out["ok"] = True
                            break
        return out
    finally:
        # 摘钩子：漏一个，下个任务就多一份回调，几十次后 dialog 全报 already handled。
        if page is not None:
            try:
                page.remove_listener("dialog", _on_dialog)
            except Exception:  # noqa: BLE001
                pass
            try:
                page.remove_listener("response", _on_response)
            except Exception:  # noqa: BLE001
                pass
        tasks = list(_dialog_tasks) + list(_resp_tasks)
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


@dataclass
class Question:
    qid: str
    qtype: int
    stem: str
    options: list[dict] = field(default_factory=list)
    value: str = ""
    # 整块题目的 innerText 原样（带题号、题型、分值、全部选项）。
    # 插件 `workExcise` 就是拿它当 `questionText` 发出去的 —— 见 `answer.payload_of`。
    raw: str = ""

    @property
    def kind(self) -> str:
        return QTYPE_NAME.get(self.qtype, f"qtype{self.qtype}")

    @property
    def letters(self) -> list[str]:
        return [o["letter"] or o["data"] for o in self.options]


def decode_questions(raw: list[dict], page_html: str) -> list[Question]:
    """把 PARSE_JS 的原始输出转成 Question（**不解码**字形混淆）。

    这里不再走 cxfont：那套实现给每个码位渲染 120px 位图、和 21245×3 个候选
    字形做余弦相似度，稳态吃 1.5 GB 内存、峰值 3 GB，正确率还只有 86%。
    `cxdec` 走的是 md5(glyphToPath) 查表（20881 条，准确），代价是必须在
    frame 里跑 JS —— 所以解码挪到 `questions()` 里做，见下面的 `decode_with_cxdec`。
    """
    out: list[Question] = []
    for it in raw:
        opts = [{"data": o["data"], "letter": o["letter"],
                 "text": o["text"], "raw": o["text"]} for o in it["opts"]]
        out.append(Question(qid=it["qid"], qtype=it["qtype"], stem=it["stem"],
                            options=opts, value=it.get("value") or "",
                            raw=it.get("raw") or ""))
    return out


def _rebuild_raw(q: Question) -> str:
    """按插件的形状重建「整块题面」。

    插件发出去的是 `node.innerText`，长这样（2026-12-11 实测原文）：

        1 【单选题】 下列哪项不是国际社会普遍诉求？（3.3分）
        A 重走战争冲突的老路 B 求稳定 C 促和平 D 谋发展 上次作答批阅结果：

    所以重建时保留：**题型前缀**、**分值**、**选项字母 + 正文**。
    不保留「上次作答批阅结果」那一行 —— 第一次作答时它是空的，带上没意义，
    而且实测对答案没有影响。
    """
    parts = [q.stem.strip()]
    for o in q.options:
        letter = str(o.get("letter") or "").strip()
        text = str(o.get("text") or "").strip()
        if text:
            parts.append(f"{letter} {text}" if letter else text)
    return " ".join(parts)


async def decode_with_cxdec(frame, qs: list[Question],
                            page_html: str | None = None) -> None:
    """就地解码题干与选项文字。失败时保留密文，不抛异常。"""
    if not qs:
        return
    from . import cxdec

    stems = [q.stem for q in qs]
    flat = [str(o.get("text") or "") for q in qs for o in q.options]
    try:
        dec_stems = await cxdec.decode_texts(frame, stems, page_html)
    except Exception:  # noqa: BLE001  解不出来就退回密文，别让整卷失败
        dec_stems = []
    try:
        dec_flat = await cxdec.decode_texts(frame, flat, page_html) if flat else []
    except Exception:  # noqa: BLE001
        dec_flat = []
    for i, q in enumerate(qs):
        if i < len(dec_stems) and dec_stems[i]:
            q.stem = dec_stems[i]
    k = 0
    for q in qs:
        for o in q.options:
            if k < len(dec_flat) and dec_flat[k]:
                o["text"] = dec_flat[k]
            k += 1
    # `raw` 也要跟着解码 —— 它在 DOM 里是密文（整个节点都在 `font-cxsecret` 里），
    # 直接发出去接口读到的是乱码。这里用**解码后的题干与选项**按插件的形状重建：
    #     1 【单选题】 题干（3.3分） A 选项1 B 选项2 …
    # 而不是把密文串整个丢给 cxdec（那样连题号「1」、字母 A/B/C 都会被当成字形
    # 去查表，反而可能被换掉）。
    for q in qs:
        q.raw = _rebuild_raw(q)


async def find_work_frame(page):
    """返回真正的答题页 frame。

    学习通有两套 URL，都要认：
      * 老：`mooc-ans/work/doHomeWorkNew?...` / `.../dowork`
      * 新：`mooc-ans/api/work?api=1&workId=…`（**没有** `submit=true` 时是答题页）
    只认老的会让「整节一个测验」那种课件（实测「国家安全教育」9.5）找不到
    答题页 —— 页面明明已经挂上了，调用方却报「没找到测试」。
    """
    for f in page.frames:
        u = (f.url or "").lower()
        if "dohomeworknew" in u or "dowork" in u:
            return f
    for f in page.frames:
        u = (f.url or "").lower()
        # 新式：/api/work 且不是成绩页（没有 submit=true）
        if "/api/work" in u and "submit=true" not in u:
            return f
    return None


def is_result(frame) -> bool:
    try:
        u = frame.url or ""
    except Exception:  # noqa: BLE001
        return False
    return "selectWorkQuestion" in u or "submit=true" in u


def _result_frame(page):
    for f in page.frames:
        try:
            if is_result(f):
                return f
        except Exception:  # noqa: BLE001
            continue
    return None


async def open_quiz(page, timeout_ms: int = 8000):
    """点开当前章节里的测验任务点。

    返回**答题页** frame（`doHomeWorkNew`），如果这张测验已经交过、点开直接是成绩页，
    就返回成绩页 frame —— 调用方用 `is_result(frame)` 区分。
    """
    frame = await find_work_frame(page)
    if frame is not None:
        return frame
    res = _result_frame(page)
    if res is not None:
        return res
    cards = next((f for f in page.frames if "knowledge/cards" in f.url), None)
    if cards is None:
        return None
    els = await cards.query_selector_all(".ans-attach-ct iframe")
    for el in els:
        src = await el.get_attribute("src") or ""
        if "work" not in src and "exam" not in src:
            continue
        try:
            await el.click(timeout=timeout_ms)
        except Exception:  # noqa: BLE001
            await el.evaluate("e => e.click()")
        for _ in range(30):
            await page.wait_for_timeout(400)
            frame = await find_work_frame(page)
            if frame is not None:
                return frame
            res = _result_frame(page)
            if res is not None:
                return res
    return None


async def questions(frame, timeout_ms: int = 20_000) -> list[Question]:
    try:
        await frame.wait_for_selector(".singleQuesId", timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        pass
    raw = await frame.evaluate(PARSE_JS)
    html = await frame.content()
    qs = decode_questions(raw, html)
    await decode_with_cxdec(frame, qs, html)
    return qs


async def fill(frame, plan: dict[str, str]) -> list[dict]:
    """plan: qid -> 'A' / 'ABD' / 'true' / 'false'（选择型）"""
    return await frame.evaluate(FILL_JS, plan)


async def fill_text(frame, plan: dict[str, str]) -> list[dict]:
    return await frame.evaluate(TEXT_JS, plan)


async def save(frame) -> None:
    try:
        await frame.click("#tempsave", timeout=4000)
    except Exception:  # noqa: BLE001
        await frame.evaluate("() => document.querySelector('.btnSave')?.click()")
    await frame.wait_for_timeout(1500)


def plan_from_letters(items: list[Question], answers: dict[int, str]) -> dict[str, str]:
    """answers: 题号(1-based) -> 'A' / 'true' / 填空文本 …

    注意：这个函数不区分题型，选择题和填空题都可能被塞进同一个 plan。
    `fill()` 的 FILL_JS 只按选项 `data` 点标签，对填空题（qtype 2，没有 `li`）
    会返回 `{ok: false, why: "no option"}`；真正的填空文本要交给 `fill_text()`。
    所以调用方要把 plan 拆成两份，见 `split_plan()`。
    """
    plan: dict[str, str] = {}
    for i, q in enumerate(items, 1):
        if i in answers:
            plan[q.qid] = answers[i]
    return plan


def guess_letters(items: list[Question],
                  answers: dict[int, str]) -> dict[int, str]:
    """给**还没答案的选择题**猜一个，返回 {题号: 字母}。

    为什么必须猜：学习通的交卷按钮会先跑 `toadd()`，它逐题检查隐藏域
    `answer<qid>`，只要有任意一题空着就弹「您还有未做完的 XXXX ，确认提交吗？」。
    我们这边是「点 popno 中止」—— 于是整卷交不上去，这一节的章节测验任务点
    永远挂着，目录永远差 1 个（实测 6.1：接口对单选题回了幻觉答案 `系统`，
    letter_of() 拿不到字母 → Q1 留空 → 交卷被拦 → 40 节里就这一节不绿）。

    章节测验是**任务点**，交上去才是目的，分数是次要的；宁可猜错也不能不交。
    所以只对客观题猜（单选/多选/判断），填空与主观题不猜 —— 那些猜了也是
    错答案，还占掉「未做完」的提示价值。

    猜法：单选/判断取第一个选项；多选也取第一个（部分给分，总比空着强）。
    判断题的选项字母在 DOM 里就是 A/B（A=对 B=错），所以同样取第一个。
    """
    out: dict[int, str] = {}
    for i, q in enumerate(items, 1):
        if answers.get(i):
            continue
        if q.qtype not in (0, 1, 3):
            continue
        letters = [str(o.get("letter") or o.get("data") or "").strip()
                   for o in q.options]
        letters = [x for x in letters if x]
        if not letters:
            continue
        out[i] = letters[0]
    return out


def split_plan(items: list[Question],
               plan: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """把 plan 拆成（选项型, 填空型）。

    整份 plan 都丢给 `fill()` 不行：`fill()` 只会点选项，填空题（qtype 2）永远
    填不上，而 `filled` 只统计 `ok`，填空题的失败会被当成"没填上"混在一起，
    看起来像是题库缺答案。拆开之后：选项型走 `fill()`，填空型走
    `fill_text()`，两者结果合并。
    """
    kind = {q.qid: q.qtype for q in items}
    picks: dict[str, str] = {}
    texts: dict[str, str] = {}
    for qid, val in plan.items():
        if not val:
            continue
        if kind.get(qid) in FREE_TEXT_QTYPES:   # 填空/判断/简答/论述/计算…：自由文本
            texts[qid] = val
        else:
            picks[qid] = val
    return picks, texts


async def fill_all(frame, items: list[Question],
                   plan: dict[str, str]) -> list[dict]:
    """选项型 + 填空型一起填，返回合并后的结果（每条带 qid/ok/why）。"""
    picks, texts = split_plan(items, plan)
    out: list[dict] = []
    if picks:
        out.extend(await fill(frame, picks))
    if texts:
        out.extend(await fill_text(frame, texts))
    return out


async def redo(page, timeout_ms: int = 20_000):
    """成绩页点「重做 (剩余 N 次)」，返回重新打开后的答题 frame。

    成绩页 `selectWorkQuestionYiPiYue` 上是明文（题干 + 正确答案 + 得分），
    所以「先交一次换答案、再重做一次交满分」可行 —— 代价是消耗一次重做机会。
    """
    target = None
    for f in page.frames:
        try:
            if "selectWorkQuestion" in f.url or ("api/work" in f.url and "submit=true" in f.url):
                target = f
                break
        except Exception:  # noqa: BLE001
            continue
    if target is None:
        return None
    try:
        # 「重做」链路是 redoTest() → workPop(确认) → retest()；retest() 自己
        # 会 GET /work/retest 再 location.href = data.url，确认按钮不在同一 frame，
        # 所以直接调 retest()。
        await target.evaluate("""() => {
            if (typeof retest === 'function') { window.lock = 0; retest(); return true; }
            const a = [...document.querySelectorAll('a,button,span')]
                .find(e => /重做/.test(e.innerText || ''));
            if (a) { a.click(); return true; }
            return false;
        }""")
    except Exception:  # noqa: BLE001
        return None
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout_ms / 1000
    while loop.time() < end:
        for f in page.frames:
            try:
                if "doHomeWorkNew" in f.url or "dowork" in f.url:
                    await f.wait_for_selector(".singleQuesId", timeout=8000)
                    return f
            except Exception:  # noqa: BLE001
                continue
        await asyncio.sleep(0.6)
    return None
