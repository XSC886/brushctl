"""字体解码的「错字纠正表」。

插件那张 md5→字 的表跟网站字体不是同一版，个别字形会解成近似字（佗/位、靣/面、囯/国）。
成绩页的题干是明文，正好拿来做对齐训练：把 (解码结果, 明文) 逐字对齐，
统计替换对，存下来，下次解码后直接纠正。

用法：
    from brushctl.farm import cxfix
    cxfix.learn([(decoded_stem, clean_stem), ...])
    text = cxfix.fix(text)
"""
from __future__ import annotations

import difflib
import json
import threading
from pathlib import Path

PATH = Path(__file__).resolve().parent.parent.parent / "data" / "font_fix.json"
_LOCK = threading.Lock()
_CACHE: dict[str, str] | None = None


def _is_common(ch: str) -> bool:
    """是不是 GB2312 一级汉字（3755 个最常用字）。

    为什么需要这个判断：`learn()` 拿「解密出来的题干」和「成绩页明文题干」逐字
    对齐，一旦两边断行/长度不一致，偶尔会学出「常用字 -> 生僻字」这种**反向**记录。
    实测 `data/font_fix.json` 里混进了 65 条这样的（`国 -> 二`、`的 -> 瓚`、
    `是 -> 擮`、`中 -> 擩`），后果是 `fix()` 把本来干净的成绩页明文也污染成乱码，
    而这份污染又会被 `qbank.put()` 写进题库 —— 题库 529 条里 360 条带乱码，
    源头就在这里。
    """
    try:
        b = ch.encode("gb2312")
    except (UnicodeEncodeError, LookupError):
        return False
    return len(b) == 2 and 0xB0 <= b[0] <= 0xD7


def _load() -> dict[str, str]:
    global _CACHE
    if _CACHE is None:
        if PATH.exists():
            try:
                raw = json.loads(PATH.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                # 坏文件不该让整条答题链路挂掉：当成空表继续跑，下次 learn 会覆盖。
                raw = {}
            # 历史遗留的反向记录就地过滤掉（见 _is_common 的说明）。
            # 只读时过滤、不主动写回文件，避免 fix() 变成有副作用的操作。
            #
            # 判据是「键必须是生僻字」而不是「键常用且值生僻」：
            # 解码砸出来的错字一定是生僻字形，而正确的那一侧一定是常用字。
            # 之前只挡了「常用 -> 生僻」，漏掉了两边都常用的错向记录
            # （`性 -> 掷` 实测把「流动性」改成「流动掷」），一样会污染明文。
            _CACHE = {str(k): str(v) for k, v in raw.items()
                      if len(str(k)) == 1 and not _is_common(str(k))}
        else:
            _CACHE = {}
    return _CACHE


def _save(m: dict[str, str]) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    # 原子写：直接 write_text 时进程若在写一半被杀会留下半个 JSON，
    # 下次 _load() 抛 JSONDecodeError，整个解码链路跟着挂。
    tmp = PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(m, ensure_ascii=False, indent=0, sort_keys=True),
                   encoding="utf-8")
    tmp.replace(PATH)


def learn(pairs: list[tuple[str, str]]) -> dict[str, str]:
    """从 (解码文本, 正确文本) 里学替换对。返回新增/更新的条目。"""
    global _CACHE
    with _LOCK:
        m = dict(_load())
        added: dict[str, str] = {}
        for got, want in pairs:
            if not got or not want or got == want:
                continue
            sm = difflib.SequenceMatcher(None, got, want, autojunk=False)
            for tag, i1, i2, j1, j2 in sm.get_opcodes():
                if tag != "replace" or (i2 - i1) != (j2 - j1):
                    continue
                for a, b in zip(got[i1:i2], want[j1:j2]):
                    if a == b or a.isspace() or b.isspace():
                        continue
                    if a.isascii() and b.isascii():
                        continue
                    # 只学「生僻字 -> 常用字」这一个方向。反过来的记录（国 -> 二、
                    # 的 -> 瓚）是逐字对齐错位产生的事故，会污染明文题干，见 _is_common。
                    if _is_common(a) and not _is_common(b):
                        continue
                    added[a] = b
        if added:
            m.update(added)
            _save(m)
            _CACHE = m
        return added


def fix(text: str) -> str:
    m = _load()
    if not m or not text:
        return text
    return "".join(m.get(ch, ch) for ch in text)
