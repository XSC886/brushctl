"""章节测验题库：题干 -> 答案。

为什么要有题库而不是"在线搜答案"：
- 插件自己的搜题接口走 `passport.daxuesoutijiang.com`，本机网络打不通（见 README 第 14 节），
  所以运行时没有可用的在线答案源；
- 超星章节测验的**成绩页是明文的**（题干、我的答案、正确答案、每题得分都能读），
  一次交卷就能把整卷正确答案换回来 —— 这是最干净、最不花钱的答案来源。

于是策略是：先查本地题库，能全答就交卷并把这次学到的正确答案写回题库；
查不全就不交卷（只保存草稿），把缺的题号记进事件里，等题库补上再跑一次。
同一门课的测验在不同账号/不同学期会重复出现，题库会越跑越全。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import re
import threading
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

BANK_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "quiz_bank.json"
_LOCK = threading.RLock()
_CACHE: dict[str, dict[str, Any]] | None = None
# 题库文件的 (mtime, size)。`_CACHE` 加载后不会自动重读，靠这个指纹发现
# 「手工清理题库」「另一个进程写题库」这类外部改动；否则 put() 还会把旧缓存
# 整份写回去，覆盖掉别人的清理结果。
_STAMP: tuple[float, int] | None = None
# 模糊匹配用的扁平索引：[(norm_stem, qtype, answer, len(norm_stem)), ...]
# 为什么要它：对库里全部条目跑 norm_stem()（一次正则 + 一次 cxfix 查表），
# 题库上千条时单题几十毫秒、一整卷 30 题就是秒级。只在题库变化时重建一次。
_INDEX: list[tuple[str, int | None, str, int, list[dict[str, str]]]] | None = None
# 建 `_INDEX` 时 `data/font_fix.json` 的指纹：纠正表变了索引就得重建。
_INDEX_FIX_STAMP: tuple[float, int] | None = None


def norm_opt(text: Any) -> str:
    """选项文本归一化：只留汉字字母数字。用来判断「这个字母指的是哪个选项」。"""
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", str(text or ""))


def _optlist(options: Any) -> list[dict[str, str]]:
    """把 quiz.Question.options / 接口 / 裸字母统一成 [{letter, text}]。

    text 一律归一化（去标点空白），因为题库里的选项是从解密页面抄来的，
    和下一次打开时相比可能差标点、差空格。
    """
    out: list[dict[str, str]] = []
    for o in options or []:
        if isinstance(o, dict):
            letter = str(o.get("letter") or o.get("key") or "").upper()
            text = o.get("text") if o.get("text") is not None else o.get("value")
        else:
            letter, text = str(o).upper(), ""
        if letter or text:
            out.append({"letter": letter, "text": norm_opt(text)})
    return out


_BARE_LETTER = re.compile(r"^[A-H]{1,4}$")

# 多选题答案（选项原文）之间的分隔符。选择题选项文本经过 norm_opt() 只留
# 汉字/字母/数字，所以这个全角竖线永远不会出现在选项文本里，可以安全拆分。
_SEP = "｜"


def _answer_text(answer: Any, opts: list[dict[str, str]]) -> str:
    """把字母答案换成「正确选项的原文」。

    `'B'` + 选项 -> `'金本位制'`；多选题 `'AC'` -> `'金银复本位制｜金块本位制'`。

    为什么不再存字母：字母只在选项顺序完全一致时才成立，老师把 A/B 一调换，
    库里的 'B' 就指向另一个选项了。存原文之后，同一道题换个顺序也能按文字
    重新定位（`_answer_letters`），而且人看题库时一眼就知道答案是什么。

    转不了就原样返回（老数据里字母在选项里找不到，交给 `_remap` 那条老路）。
    """
    s = str(answer or "").strip()
    if not s or s.lower() in ("true", "false"):
        return s
    if not opts or not _BARE_LETTER.match(s.upper()):
        return s
    by_letter = {o["letter"]: o["text"] for o in opts if o["letter"] and o["text"]}
    want = sorted(set(ch for ch in s.upper() if "A" <= ch <= "H"))
    parts = [by_letter[ch] for ch in want if ch in by_letter]
    if not parts or len(parts) != len(want):
        return s
    return _SEP.join(parts)


def _answer_letters(answer: Any, stored: list[dict[str, str]],
                    now: list[dict[str, str]],
                    qtype: int | None = None) -> str | None:
    """题库里的答案（选项原文）-> 当前这份卷子的字母。

    这是 `_remap` 的上层：题库存的是「金本位制」，这次卷子里它可能排在 C，
    就返回 'C'。**对不上就返回 None**（宁可这题当没查到，也不要按旧顺序瞎点）。
    """
    s = str(answer or "").strip()
    if not s:
        return None
    if qtype not in (None, 0, 1):
        return s            # 填空/简答/论述：答案就是文本本身，没有选项可映射
    if s.lower() in ("true", "false"):
        return s.lower()
    if _BARE_LETTER.match(s.upper()):
        # 老条目还是裸字母：只能靠库里的选项文本校准；没有文本就无解（别猜）。
        if not stored or not now:
            return None
        return _remap(s.upper(), stored, now)
    if not now:
        return None
    letters = {o["letter"] for o in now if o["letter"]}
    picked: list[str] = []
    for part in s.split(_SEP):
        part = part.strip()
        if not part:
            continue
        hit = next((o["letter"] for o in now if o["text"] == part), None)
        if hit is None:
            best, best_r = None, 0.0
            for o in now:
                if len(o["text"]) < 4 or len(part) < 4:
                    continue
                r = SequenceMatcher(None, o["text"], part).ratio()
                if r > best_r:
                    best, best_r = o["letter"], r
            if best is not None and best_r >= 0.86:
                hit = best
        if hit:
            picked.append(hit)
    out = "".join(sorted(set(picked) & letters))
    return out or None


def is_bare_letter(answer: Any, options: Any = None) -> bool:
    """「只有字母、没有选项文本」的答案 —— 这类条目一律视为噪声。

    为什么：只存字母（`B`）时，字母只在选项顺序完全一致时才成立，老师把 A/B
    一调换就变成瞎猜；而且它没有任何信息可供校验，连「是不是同一份卷子」都
    判断不了。库里这种裸字母条目占了多数。
    现在只认两种答案：
      * 判断题 true/false —— 本身没有选项，天然唯一；
      * 选择题的**选项原文**（`_answer_text()` 存的就是原文，多选题用 ｜ 分隔）。
    裸字母只可能来自老数据：不参与匹配，也不会再被写进题库。
    """
    if options:
        return False
    s = str(answer or "").strip()
    if s.lower() in ("true", "false"):
        return False
    return bool(_BARE_LETTER.match(s.upper()))


def norm_stem(text: str) -> str:
    """题库键：去掉题号/空白/标点/分值尾巴，只留汉字字母数字。

    为什么还要去分值：学习通答题页的题干**自带分值**，成绩页不带 ——

        答题页: `【单选题】 2014年5月…不包括以下哪一项？（3.3分）`
        成绩页: `2014年5月…不包括以下哪一项`

    不清掉的话，`（3.3分）` 会被归一成 `33分` 粘在题干末尾，两边的
    `key_of()` 就不一样，**同一道题永远匹配不上**。实测：题库里明明有
    `调查发现…哪一项`，答题页题干带 `（3.3分）` 时查不到（命中 0/30）。
    这类失效最阴 —— 不报错，只是静默地一次都命中不了。
    """
    s = re.sub(r"^\s*[\(（]?\d+[\)）]?[、.．]\s*", "", text or "")
    s = re.sub(r"【[^】]{1,8}】", "", s)
    # 分值尾巴：`（3.3分）` / `(3.3分)` / `3.3分` / `（共10分）`
    s = re.sub(r"[\(（]?\s*共?\s*\d+(\.\d+)?\s*分\s*[\)）]?", "", s)
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", s)


def key_of(stem: str) -> str:
    return hashlib.md5(norm_stem(stem).encode("utf-8")).hexdigest()[:16]


def _invalidate_index() -> None:
    global _INDEX
    _INDEX = None


def reset_for_tests() -> None:
    """丢掉进程内缓存（题库文件被换掉/测试里改 BANK_PATH 时用）。"""
    global _CACHE, _INDEX, _STAMP, _INDEX_FIX_STAMP
    with _LOCK:
        _CACHE = None
        _INDEX = None
        _STAMP = None
        _INDEX_FIX_STAMP = None


def _stamp() -> tuple[float, int] | None:
    try:
        st = BANK_PATH.stat()
    except OSError:
        return None
    return (st.st_mtime, st.st_size)


def _fix_stamp() -> tuple[float, int] | None:
    """`data/font_fix.json` 的 (mtime, size)。

    索引里的题干是过了一遍 `cxfix.fix()` 的，纠正表一变，索引就过期了。
    以前 `_STAMP` 只盯 `quiz_bank.json`，于是 `cxfix.learn()` 学到新对子之后，
    已建好的 `_INDEX` 仍旧拿旧题干做模糊匹配 —— 一直到进程重启才会重建。
    """
    from . import cxfix  # 局部导入：cxfix 不依赖 qbank，避免循环

    path = getattr(cxfix, "PATH", None)
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime, st.st_size)


def _load_unlocked() -> dict[str, dict[str, Any]]:
    global _CACHE, _STAMP, _INDEX
    now_stamp = _stamp()
    if _CACHE is not None and now_stamp == _STAMP:
        return _CACHE
    if BANK_PATH.exists():
        try:
            _CACHE = json.loads(BANK_PATH.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            # 读失败不要把旧缓存丢掉（半个 JSON 可能是别人写到一半）。
            if _CACHE is None:
                _CACHE = {}
            return _CACHE
    else:
        _CACHE = {}
    _STAMP = now_stamp
    _INDEX = None
    return _CACHE


def _load() -> dict[str, dict[str, Any]]:
    """Return a detached snapshot so callers never mutate shared cache unlocked."""
    with _LOCK:
        return {k: dict(v) for k, v in _load_unlocked().items()}


def _index_unlocked() -> list[tuple[str, int | None, str, int, list[dict[str, str]]]]:
    """扁平索引，懒构建；题库或字体纠正表一变就重建。

    为什么还要盯 `font_fix.json`：索引里存的是 `cxfix.fix()` 之后的题干，
    纠正表新增一条，已有索引里所有含那个字的题干就都过期了。以前只认
    `quiz_bank.json` 的指纹，于是新学到的纠正要等进程重启才对模糊匹配生效。
    """
    global _INDEX, _INDEX_FIX_STAMP
    fix_stamp = _fix_stamp()
    if _INDEX is not None and fix_stamp == _INDEX_FIX_STAMP:
        return _INDEX
    from . import cxfix  # 局部导入：cxfix 不依赖 qbank，避免循环

    rows: list[tuple[str, int | None, str, int, list[dict[str, str]]]] = []
    for v in _load_unlocked().values():
        q = v.get("q") or ""
        if not q:
            continue
        opts = _optlist(v.get("options"))
        # 裸字母条目（老数据）不进索引：没有任何校验手段，猜错就是猜错
        if is_bare_letter(v.get("answer"), opts):
            continue
        try:
            q = cxfix.fix(q)
        except Exception:  # noqa: BLE001 纠正表坏掉不该影响查题
            pass
        qn = norm_stem(q)
        if len(qn) < 6:
            continue
        rows.append((qn, v.get("qtype"), v.get("answer"), len(qn), opts))
    _INDEX = rows
    _INDEX_FIX_STAMP = fix_stamp
    return rows


def _index() -> list[tuple[str, int | None, str, int, list[dict[str, str]]]]:
    with _LOCK:
        return [(q, t, a, n, [dict(o) for o in opts])
                for q, t, a, n, opts in _index_unlocked()]


def save() -> int:
    """全量原子落盘；锁住快照与替换，临时文件唯一且先 flush/fsync。"""
    global _STAMP
    with _LOCK:
        BANK_PATH.parent.mkdir(parents=True, exist_ok=True)
        data = _load_unlocked()
        text = json.dumps(data, ensure_ascii=False, indent=1)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{BANK_PATH.name}.", suffix=".tmp",
                                        dir=BANK_PATH.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, BANK_PATH)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        _STAMP = _stamp()
        return len(data)


def _remap(answer: str, stored: list[dict[str, str]],
           now: list[dict[str, str]]) -> str:
    """把题库里的旧字母，按选项文本映射到当前这份卷子的字母。

    为什么必须有这一步：老条目只存字母（`answer: "B"`），老师一调换选项顺序
    （题库里的 B 是「金本位」，这次卷子里「金本位」变成了 C），照抄旧字母就是错的。
    存了选项文本之后才能按文本重新定位。
    - 两边都有选项文本 → 按文本找当前字母；找不到就按相似度取最像的（≥0.86）
    - 题库没有选项（老数据）→ 原样返回旧字母（行为不变，只是无法纠错）

    `put()` 之后又多了 `_answer_text()` / `_answer_letters()` 一层：新条目存原文，
    查题时按原文定位，连选项顺序变了也能命中；只有老条目才走这里。
    """
    if not stored or not now:
        return answer
    if answer in ("true", "false"):   # 判断题没有选项文本
        return answer
    letters = {o["letter"] for o in now if o["letter"]}
    want = "".join(sorted(set(ch for ch in str(answer).upper() if ch in letters)))
    if not want:
        return answer
    picked: list[str] = []
    for old_ch in want:
        old_txt = next((o["text"] for o in stored if o["letter"] == old_ch), "")
        if not old_txt:
            picked.append(old_ch)
            continue
        hit = next((o["letter"] for o in now if o["text"] == old_txt), None)
        if hit is None:
            best, best_r = None, 0.0
            for o in now:
                if len(o["text"]) < 4 or len(old_txt) < 4:
                    continue
                r = SequenceMatcher(None, o["text"], old_txt).ratio()
                if r > best_r:
                    best, best_r = o["letter"], r
            if best is not None and best_r >= 0.86:
                hit = best
        picked.append(hit or old_ch)
    out = "".join(sorted(set(picked)))
    return out or answer


def get(stem: str, qtype: int | None = None,
        options: Any = None) -> str | None:
    """先精确命中；不中再走模糊匹配；最后按选项文本纠正字母。

    为什么要模糊：题干是从字体反混淆出来的，同一道题每次打开页面字体映射会略有不同，
    个别形近字会解错（帀/可、佘/余 …），精确 md5 因此会 miss。实测 23 题里有 7 题
    miss，全是这种"差一个字"的情况，所以必须留一条相似度兜底。

    为什么要 `options`：题库里存的是字母（'B'），字母只在"选项顺序完全一致"时
    成立 —— 老师调换 A/B 之后旧字母就错了。传入这张卷子的选项才能按选项文本
    把字母重新定位（`_remap`）。不传则没法纠正。

    裸字母条目（只存了 'B'、没存选项文本的老数据）一律当未命中：它既无法纠正
    也没有任何校验手段，用它等于按旧顺序瞎猜，属于纯噪声（`is_bare_letter`）。
    """
    now = _optlist(options)
    with _LOCK:
        data = _load_unlocked()
        row = dict(data.get(key_of(stem)) or {})
    if row and (qtype is None or row.get("qtype") in (None, qtype)):
        stored = _optlist(row.get("options"))
        if not is_bare_letter(row.get("answer"), stored):
            return _answer_letters(row.get("answer"), stored, now, row.get("qtype"))
    # 题库里早期存的题干带字体错字（佗/位、襾/而），纠正表学会之后查询串是干净的，
    # 再拿原始串比就永远差几个字。所以第二跳用"把查询串也纠正一遍"再去精确命中。
    try:
        from . import cxfix  # 局部导入：cxfix 不依赖 qbank，避免循环
        with _LOCK:
            fixed = dict(_load_unlocked().get(key_of(cxfix.fix(stem))) or {})
        if fixed and (qtype is None or fixed.get("qtype") in (None, qtype)):
            stored = _optlist(fixed.get("options"))
            if not is_bare_letter(fixed.get("answer"), stored):
                return _answer_letters(fixed.get("answer"), stored, now, fixed.get("qtype"))
    except Exception:  # noqa: BLE001 纠正表坏掉不该影响查题
        pass
    norm = norm_stem(stem)
    if len(norm) < 6:
        return None
    tol = max(2, len(norm) // 6)
    best, best_r = None, 0.0
    best_qt: int | None = None
    best_opts: list[dict[str, str]] = []
    with _LOCK:
        index = list(_index_unlocked())
    for qn, qt, ans, qlen, opts in index:
        if qtype is not None and qt not in (None, qtype):
            continue
        if abs(qlen - len(norm)) > tol:
            continue
        r = SequenceMatcher(None, norm, qn).ratio()
        if r > best_r:
            best, best_r, best_qt, best_opts = ans, r, qt, opts
    if best_r >= 0.86:
        return _answer_letters(best, best_opts, now, best_qt)
    return None


def put(stem: str, answer: str, qtype: int | None = None, source: str = "",
        options: Any = None) -> bool:
    """写入一条。answer 统一存成 'A'/'true' 这种（判断题存 true/false）。

    裸字母（选择题只学到字母、没学到选项文本）**拒绝入库** —— 见 `is_bare_letter`。
    这类条目只会在老师调换选项顺序时把人带进沟里，属于纯干扰项。

    落盘必须在锁内：`save()` 若在 `with _LOCK` 之外，两个线程同时 put 会各自
    拿到一份 data 引用再先后全量覆盖，后写的丢掉前一条。
    """
    if not stem or answer is None:
        return False
    opts = _optlist(options)
    if is_bare_letter(answer, opts):
        return False
    # 字母答案一律换成「正确选项的原文」再入库（`_answer_text`）：字母换个卷子就失效。
    answer = _answer_text(answer, opts)
    k = key_of(stem)
    with _LOCK:
        data = _load_unlocked()
        old = data.get(k)
        if old and old.get("answer") == answer and (not opts or old.get("options")):
            return False
        entry: dict[str, Any] = {"answer": answer, "qtype": qtype,
                                 "q": norm_stem(stem)[:120], "src": source}
        if opts:
            entry["options"] = opts
        elif old and old.get("options"):
            # 这次没带选项，但库里已经存过，就保留旧的（不然老条目会被洗成无选项）
            entry["options"] = old["options"]
        data[k] = entry
        _invalidate_index()
        save()
    return True


def clean_stem(stem: str) -> str:
    """成绩页抄回来的题干会带「我的答案： 对 4.4分」这类尾巴，去掉再入库。"""
    s = re.sub(r"(我的答案|正确答案|答案解析)[:：]?", " ", str(stem or ""))
    s = re.sub(r"\d+(\.\d+)?\s*分", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" ：:;；,，。")
    return s


def learn_from_result(items: list[dict[str, Any]], questions: list[Any], source: str) -> int:
    """把成绩页的「正确答案」按题号对回题目，写进题库。

    items: `quiz.submit()` 返回里的 `items`（[{no, mine, right, score}]）
    questions: `quiz.Question` 列表（同序）
    """
    learned = 0
    for it in items or []:
        no = int(it.get("no") or 0) - 1
        right = it.get("right")
        if not (0 <= no < len(questions)) or not right:
            continue
        q = questions[no]
        ans = _normalize(right, q.qtype)
        if not ans:
            continue
        # 顺手把这次的选项存进题库：以后老师调换选项顺序时，能按文本把字母纠回来
        if put(q.stem, ans, q.qtype, source=source,
               options=getattr(q, "options", None)):
            learned += 1
    return learned


def _normalize(raw: str, qtype: int | None) -> str | None:
    """成绩页答案写法 -> 我们填答案用的写法。

    ⚠️ 题型门禁必须与 `_answer_letters()` 严格互补，否则会静默污染题库：
    以前这里只对 qtype==2 做自由文本处理，其余（4/5/6/7/8/9/10/14 简答/名词
    解释/论述/计算/其他/分录/资料/完形填空）统统落到 `re.findall(r"[A-H]")`，
    于是一段中文论述答案里只要出现 A–H 的字母（"GDP"、"B 选项"、"A股"），
    就被折成「选项字母 B」入库；下次再用 `_answer_letters` 取回来，
    qtype 既然不是 0/1 就原样返回 "B"，被当成填空答案交上去。
    """
    s = (raw or "").strip()
    if not s:
        return None
    if qtype == 3:  # 判断题：成绩页给「对/错」「正确/错误」或 A/B
        if s in ("对", "正确", "√", "A", "是", "true", "True"):
            return "true"
        if s in ("错", "错误", "×", "B", "否", "false", "False"):
            return "false"
        return None
    if qtype not in (None, 0, 1):
        # 除单选/多选以外的所有题型：答案是原文，不是选项字母。
        # 与 `_answer_letters()` 的 `if qtype not in (None, 0, 1): return s` 对齐。
        return s[:200] or None
    letters = re.findall(r"[A-H]", s.upper())
    return "".join(sorted(set(letters))) or None


def stats() -> dict[str, Any]:
    data = _load()
    bare = sum(1 for v in data.values()
               if is_bare_letter(v.get("answer"), _optlist(v.get("options"))))
    return {"path": str(BANK_PATH), "count": len(data), "bare": bare}


_QTYPE_NAME = {0: "单选", 1: "多选", 2: "填空", 3: "判断", None: "未知"}


def _brief(qtype: int | None) -> str:
    return _QTYPE_NAME.get(qtype, f"类型{qtype}")


def browse(q: str = "", limit: int = 50, offset: int = 0,
           order: str = "new", bare_only: bool = False) -> dict[str, Any]:
    """题库浏览：按关键词过滤 + 分页。

    关键词同时匹配题干、答案、来源，大小写不敏感；题干是归一化过的（去标点空白、
    首题号），所以先把关键词也归一化一遍再比，否则「1、货币」这种带序号的查不到。
    """
    data = _load()
    items = list(data.items())
    if order == "old":
        pass
    else:
        items.reverse()                      # JSON 里的顺序就是入库顺序，倒过来 = 最近学的在前
    needle = norm_stem(q) if q else ""
    raw_needle = (q or "").strip().lower()
    out: list[dict[str, Any]] = []
    for k, v in items:
        stem = v.get("q") or ""
        if needle:
            hay = f"{stem} {v.get('answer') or ''} {v.get('src') or ''}".lower()
            if needle not in norm_stem(hay) and raw_needle not in hay:
                continue
        opts = _optlist(v.get("options"))
        bare = is_bare_letter(v.get("answer"), opts)
        if bare_only and not bare:
            continue
        out.append({
            "key": k,
            "q": stem,
            "answer": v.get("answer"),
            "qtype": v.get("qtype"),
            "kind": _brief(v.get("qtype")),
            "src": v.get("src") or "",
            "options": opts,
            "bare": bare,
        })
    total = len(out)
    limit = max(1, min(int(limit or 50), 500))
    offset = max(0, int(offset or 0))
    return {"total": total, "count": len(data), "limit": limit,
            "offset": offset, "items": out[offset:offset + limit]}


def drop(keys: list[str]) -> int:
    """按 key 删条目。返回真正删掉的条数。"""
    wanted = {str(k) for k in (keys or []) if str(k).strip()}
    if not wanted:
        return 0
    with _LOCK:
        data = _load_unlocked()
        gone = [k for k in wanted if k in data]
        for k in gone:
            data.pop(k, None)
        if gone:
            _invalidate_index()
            save()
    return len(gone)


def drop_bare() -> int:
    """一次清掉全部裸字母条目（老数据噪声）。"""
    with _LOCK:
        data = _load_unlocked()
        gone = [k for k, v in data.items()
                if is_bare_letter(v.get("answer"), _optlist(v.get("options")))]
        for k in gone:
            data.pop(k, None)
        if gone:
            _invalidate_index()
            save()
    return len(gone)


def migrate_letters() -> int:
    """把老条目里的字母答案就地换成「正确选项的原文」。返回改了几条。

    老题库存的是 `'B'`，选项文本还在（`options` 里有），所以能换。换不掉的
    （选项文本缺失、字母对不上）原样留着 —— 它们本来也不参与匹配。
    """
    changed = 0
    with _LOCK:
        data = _load_unlocked()
        for v in data.values():
            old = v.get("answer")
            opts = _optlist(v.get("options"))
            new = _answer_text(old, opts)
            if new != old:
                v["answer"] = new
                changed += 1
        if changed:
            _invalidate_index()
            save()
    return changed

_QTYPE_OF = {"单选题": 0, "多选题": 1, "填空题": 2, "判断题": 3, "简答题": 2, "论述题": 2}


def learn_from_items(items: list[dict], source: str = "") -> int:
    """成绩页直接给题干的那种：items = [{stem, kind, right, ...}]。

    注意这条路径拿不到选项文本（成绩页没有 iframe 里的题面），所以选择题的字母
    答案会被 `put()` 拒收 —— 这是有意的：没有选项文本的字母只会在调换顺序时
    误导，属于纯干扰项。判断题（true/false）没有这个问题，照常入库。
    """
    learned = 0
    for it in items or []:
        stem, right = it.get("stem"), it.get("right")
        if not stem or not right:
            continue
        qtype = _QTYPE_OF.get(it.get("kind") or "")
        ans = _normalize(right, qtype)
        if not ans:
            continue
        if put(clean_stem(stem), ans, qtype, source=source):
            learned += 1
    return learned




# ---------------------------------------------------------------- 一键扫题
#
# 需求：「把一门课的章节测验的正确题都存到题库，只加对的题，千万不要把错的
# 扫进去，并且只保留题干和答案的文字，不要用 abcd 去匹配」。
#
# 三件事分别落实在下面 `learn_verified`：
#
#   1. **只收对的**：判定不是「有正确答案那一行」——超星答对时**不显示**
#      `正确答案`（right=null），所以「有 right 才收」反而会把全对的卷子全丢掉。
#      正确判据是**这题拿满分**：`score >= full`。`full` 读不到时退一步，
#      要求卷面总分是 100（满分卷）且这题得分 > 0。拿不到分数就**不收**。
#   2. **只存文字**：字母答案经 `_answer_text()` 换成选项原文（`金本位制`），
#      多选题用 `｜` 连接；判断题存 `true/false`（它本身就是语义，不是字母）。
#      没有任何选项原文可换时**拒收**（否则就是用户明确不要的「按 abcd 匹配」）。
#   3. 题干过 `clean_stem()` 去掉「我的答案：」「4.4分」这类成绩页尾巴。

_SEP = "｜"          # 多选答案的分隔符（全角竖线不会出现在选项文本里）


def _is_correct(item: dict[str, Any]) -> tuple[bool, str]:
    """这题是不是**答对了**。返回 (是否对, 理由)，理由进日志。

    判据只有一个：**成绩页在题目上打的对勾**。

    学习通成绩页给每题挂一个 `.CorrectOrNot` 容器，里面的图标 class 就是结论：

        marking_dui  打勾   → 答对
        marking_cuo  打叉   → 答错
        marking_ban  半勾   → 半对（多选漏选，部分得分）
        没有图标            → 错 / 未判定

    用户的口径与此一致：「有勾的就是对的，没勾或者有半勾就是错的」。

    ⚠️ 两条**已经验证过不可用**的判据，别再写回去：

    * 用分数：页面上那个 `3.3分` / `3.4分` 是**该题分值**，答对答错都这么
      显示。实测 30 题卷：单选 3.3×10 + 判断 3.4×10 ≠ 100，「每题都得满分」
      这个推断本身就是错的。
    * 用有没有「正确答案」：答错的题超星**也不显示**正确答案（实测卷面
      96.7 的卷子 30 题全是 right=null），「有 right 才收」会把整张卷丢掉。
    """
    if item.get("correct") is True and not item.get("half") and not item.get("wrong"):
        return True, "打勾"
    if item.get("half"):
        return False, "半勾（部分得分）"
    if item.get("wrong"):
        return False, "打叉"
    if not item.get("marked"):
        return False, "没有对勾/打叉标记（按约定算错）"
    return False, "标记不明"


def _letters_to_text(answer: str, opts: list[dict[str, str]],
                     qtype: int | None) -> str | None:
    """把 `D` / `ACD` 换成选项原文；换不出来返回 None（= 拒收）。

    这就是用户要求的那条：**不要用 abcd 去匹配**。题库里存 `普通媒介`，
    下次哪怕老师把选项顺序改成 A、B、C、D 互换，也能按文字重新定位。
    """
    s = str(answer or "").strip()
    if not s:
        return None
    # 判断题：成绩页给的是「对/错」「正确/错误」「√/×」，也有直接给 true/false。
    # 它不存在「选项顺序」问题，所以统一成 true/false 存（语义而非字母）。
    if qtype == 3 or s in ("对", "错", "正确", "错误", "√", "×", "是", "否"):
        return {"对": "true", "正确": "true", "√": "true", "是": "true",
                "true": "true", "True": "true",
                "错": "false", "错误": "false", "×": "false", "否": "false",
                "false": "false", "False": "false"}.get(s)
    if s.lower() in ("true", "false"):
        return s.lower()
    by_letter = {o["letter"]: o["text"] for o in opts
                 if o.get("letter") and o.get("text")}
    if not by_letter:
        return None
    want = [ch for ch in s.upper() if "A" <= ch <= "H"]
    if not want:
        # 已经是文字答案（填空题/简答）：直接用
        return s[:200]
    parts = [by_letter[ch] for ch in want if ch in by_letter]
    if len(parts) != len(set(want)):
        return None          # 有字母在选项里找不到 → 不能瞎猜
    return _SEP.join(dict.fromkeys(parts))


def learn_verified(items: list[dict[str, Any]], paper_score: float | None = None,
                   source: str = "", dry_run: bool = False) -> dict[str, Any]:
    """一键扫题：只把**答对的题**按文字入库。

    「答对」的唯一判据是成绩页上的**对勾**（见 `_is_correct`）——
    不看分数，也不看有没有「正确答案」。`paper_score` 只用于日志/统计。

    返回 `{"added": n, "picked": [...], "skipped": [...]}`，`skipped` 带理由，
    直接进任务日志 —— 用户能看见「为什么不收这一题」，不用猜。
    """
    items = list(items or [])
    added = 0
    picked: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for it in items:
        stem = clean_stem(it.get("stem") or "")
        kind = it.get("kind")
        qtype = _QTYPE_OF.get(kind or "")
        ok, why = _is_correct(it)
        if not ok:
            skipped.append({"no": it.get("no"), "why": why, "stem": stem[:40]})
            continue
        if not stem or len(stem) < 4:
            skipped.append({"no": it.get("no"), "why": "题干太短/为空", "stem": stem[:40]})
            continue
        # 答对的题：超星不显示「正确答案」，用「我的答案」就是正确答案。
        raw_ans = it.get("right") or it.get("mine")
        if not raw_ans:
            skipped.append({"no": it.get("no"), "why": "没有答案文本", "stem": stem[:40]})
            continue
        opts = _optlist(it.get("opts") or [])
        ans = _letters_to_text(str(raw_ans), opts, qtype)
        if not ans:
            skipped.append({"no": it.get("no"),
                            "why": "换不出选项文字（只有字母），按约定不收",
                            "stem": stem[:40]})
            continue
        if dry_run:
            picked.append({"stem": stem[:60], "answer": ans, "kind": kind})
            added += 1
            continue
        if put(stem, ans, qtype, source=source, options=it.get("opts") or None):
            added += 1
            picked.append({"stem": stem[:60], "answer": ans, "kind": kind})
        else:
            skipped.append({"no": it.get("no"), "why": "题库里已有相同答案",
                            "stem": stem[:40]})
    return {"added": added, "picked": picked, "skipped": skipped, "paper": paper_score}


# ---------------------------------------------------------------- 导出 / 导入
#
# 需求：把题库导出成文件、也能从文件导回来。
#
# 三个设计点，都踩过坑：
#   1. **导出必须包含选项原文**。题库里存的是 `普通媒介` 而不是 `D`，
#      但重新定位到某次卷子的字母需要 `options`（见 `_answer_letters`）。
#      只导 `q/answer` 的话，导回来就无法落到选项上。
#   2. **导入按题干去重**，键就是 `key_of()`（`norm_stem` 的 md5）——
#      和 `put()` 完全同一套，所以「同一题排版不同」也能合并。
#   3. **导入不覆盖已有条目**（除非显式 `overwrite`）。两个题库合并时，
#      后导入的那份不该把先来的正确答案改掉 —— 多数情况下先来的那份
#      是本地实测过、更可信的。

def export_items() -> list[dict[str, Any]]:
    """整库导出成 `[{q, answer, qtype, options, src}]`（按题干排序，稳定输出）。"""
    with _LOCK:
        data = _load_unlocked()
        rows = []
        for k, v in data.items():
            rows.append({"key": k,
                         "q": v.get("q") or "",
                         "answer": v.get("answer") or "",
                         "qtype": v.get("qtype"),
                         "options": v.get("options") or [],
                         "src": v.get("src") or ""})
    rows.sort(key=lambda x: x["q"])
    return rows


def export_json() -> str:
    """给用户下载/备份的 JSON。带版本号，方便以后升级格式。"""
    payload = {
        "format": "brushctl-quiz-bank",
        "version": 1,
        "count": len(_load()),
        "exported_at": __import__("time").strftime("%Y-%m-%d %H:%M:%S"),
        "items": export_items(),
    }
    return json.dumps(payload, ensure_ascii=False, indent=1)


def export_csv() -> str:
    """CSV：题干 / 答案 / 题型 / 选项 / 来源。用 Excel 打开也不乱码（带 BOM）。"""
    import csv
    import io

    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["题干", "答案", "题型", "选项", "来源"])
    for it in export_items():
        opts = " | ".join(f"{o.get('letter')}.{o.get('text')}"
                          for o in (it.get("options") or []) if o.get("text"))
        w.writerow([it["q"], it["answer"],
                    _brief(it.get("qtype")) if it.get("qtype") is not None else "",
                    opts, it.get("src") or ""])
    return "\ufeff" + buf.getvalue()      # BOM：Excel 中文不乱码


def export_txt() -> str:
    """纯文本：一行一题 `题干<TAB>答案`。最方便人肉看和 grep。"""
    return "\n".join(f"{it['q']}\t{it['answer']}" for it in export_items()) + "\n"


def _parse_csv(text: str) -> list[dict[str, Any]]:
    import csv
    import io

    text = text.lstrip("\ufeff")
    rows = list(csv.DictReader(io.StringIO(text)))
    out = []
    for r in rows:
        q = (r.get("题干") or r.get("q") or r.get("question") or "").strip()
        a = (r.get("答案") or r.get("answer") or "").strip()
        if not q or not a:
            continue
        # 选项列是 `A.同学 | B.老师` 这种；能解析就带上，没有也不影响
        opts = []
        for part in (r.get("选项") or r.get("options") or "").split("|"):
            part = part.strip()
            if len(part) >= 2 and part[0] in "ABCDEFGH" and part[1] in ".、． ":
                opts.append({"letter": part[0], "text": part[2:].strip()})
        out.append({"q": q, "answer": a,
                    "qtype": _qtype_of_name(r.get("题型") or ""),
                    "options": opts, "src": r.get("来源") or "import:csv"})
    return out


def _parse_txt(text: str) -> list[dict[str, Any]]:
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "\t" in line:
            q, a = line.split("\t", 1)
        elif "||" in line:
            q, a = line.split("||", 1)
        else:
            continue
        q, a = q.strip(), a.strip()
        if q and a:
            out.append({"q": q, "answer": a, "qtype": None,
                        "options": [], "src": "import:txt"})
    return out


_QTYPE_BY_NAME = {v: k for k, v in _QTYPE_OF.items()}


def _qtype_of_name(name: str) -> int | None:
    name = (name or "").strip()
    return _QNAME_TO_QTYPE.get(name) if name else None


# 中文题型名 → qtype 码（比 `_QTYPE_OF` 宽：把「单选」这种简写也认了）
_QNAME_TO_QTYPE = {
    "单选": 0, "单选题": 0, "多选": 1, "多选题": 1,
    "填空": 2, "填空题": 2, "判断": 3, "判断题": 3,
    "简答": 4, "简答题": 4, "名词解释": 5, "论述": 6, "论述题": 6,
    "计算": 7, "计算题": 7, "其他": 8, "分录": 9, "资料": 10,
    "连线": 11, "完形填空": 14, "阅读理解": 15,
}


def import_items(items: list[dict[str, Any]], *, overwrite: bool = False,
                 source: str = "import") -> dict[str, Any]:
    """把外部条目合并进题库，按题干去重。

    * `overwrite=False`（默认）：已存在的题**保持原样**，只补新题。
      合并两份题库时这是安全的 —— 先来的那份通常是本地实测过的。
    * `overwrite=True`：用导入的答案覆盖同题旧答案（换课时用）。

    返回 `{added, updated, skipped, bad}`，`bad` 列出被 `put()` 拒绝的原因
    （裸字母、题干太短等），直接展示给用户，不做静默丢弃。
    """
    added = updated = skipped = 0
    bad: list[dict[str, Any]] = []
    for it in items or []:
        q = str(it.get("q") or it.get("stem") or "").strip()
        a = str(it.get("answer") or "").strip()
        if not q or not a:
            bad.append({"q": q[:40], "why": "题干或答案为空"})
            continue
        k = key_of(q)
        with _LOCK:
            exists = k in _load_unlocked()
        if exists and not overwrite:
            skipped += 1
            continue
        qtype = it.get("qtype")
        if not isinstance(qtype, int):
            qtype = _qtype_of_name(it.get("题型") or "") if it.get("题型") else None
        ok = put(q, a, qtype, source=str(it.get("src") or source),
                 options=it.get("options") or None)
        if not ok:
            bad.append({"q": q[:40], "why": "被题库规则拒绝（裸字母/题干太短/重复）"})
            continue
        if exists:
            updated += 1
        else:
            added += 1
    return {"added": added, "updated": updated, "skipped": skipped,
            "bad": bad[:50], "bad_count": len(bad), "count": len(_load_unlocked())}


def import_text(text: str, fmt: str = "", *, overwrite: bool = False
                ) -> dict[str, Any]:
    """从文本导入，自动识别 JSON / CSV / TXT。

    识别顺序：先按内容嗅（JSON 以 `{` 开头、CSV 有「题干」表头），
    再退回文件名后缀（`fmt` 参数）。这样用户直接粘贴内容也能用。
    """
    raw = (text or "").lstrip("\ufeff").strip()
    if not raw:
        return {"added": 0, "updated": 0, "skipped": 0, "bad": [],
                "bad_count": 0, "count": stats()["count"],
                "err": "内容为空"}
    fmt = (fmt or "").lower().lstrip(".")
    items: list[dict[str, Any]] = []
    if raw.startswith("{") or raw.startswith("[") or fmt == "json":
        try:
            data = json.loads(raw)
        except ValueError as exc:
            return {"added": 0, "updated": 0, "skipped": 0, "bad": [],
                    "bad_count": 0, "count": stats()["count"],
                    "err": f"JSON 解析失败：{exc}"}
        if isinstance(data, dict):
            items = data.get("items") or data.get("data") or []
            # 也接受「原样的题库字典」：{key: {q, answer, ...}}
            if not items and data and all(isinstance(v, dict) for v in data.values()):
                items = [dict(v, key=k) for k, v in data.items()]
        elif isinstance(data, list):
            items = data
    elif "题干" in raw.split("\n", 1)[0] or fmt == "csv":
        items = _parse_csv(raw)
    else:
        items = _parse_txt(raw)
    if not items:
        return {"added": 0, "updated": 0, "skipped": 0, "bad": [],
                "bad_count": 0, "count": stats()["count"],
                "err": "没解析出任何条目（检查格式：JSON / CSV 带「题干」表头 / 每行「题干TAB答案」）"}
    return import_items(items, overwrite=overwrite)
