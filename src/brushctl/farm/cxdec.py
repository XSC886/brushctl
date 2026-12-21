"""用插件自己的 Typr + md5 + 对照表，在页面里还原 font-cxsecret 的题干。

为什么在页面里做：对照表的键是 `md5(JSON.stringify(Typr.U.glyphToPath(font, g))).slice(24)`，
那个 path JSON 只有 Typr 能算，Python 侧复现不了。所以把插件自带的
`lib/TyprMd5.js`（39 KB，Typr + md5）注入页面，再把从 `SideBar` 里抽出来的
20,881 条对照表（`data/cxfont_table.json`）传进去，逐码位建映射。

调用： `await decode_texts(page, [stem1, stem2, ...], html=frames_html)`
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent          # 项目根
DATA = ROOT / "data"

# TyprMd5.js 的查找顺序：项目内 data/lib（自带、随备份走）→ 打过补丁的扩展 →
# 镜像里的 seed/（容器版把 assets/ 播种到 /app/seed，挂载卷被清也能用）→ 原始样本副本。
# 之前这里写死了原始样本的绝对路径，样本一删整个 AI 解题就 FileNotFoundError，这里改成候选列表。
LIB_CANDIDATES = (
    DATA / "lib" / "TyprMd5.js",
    ROOT / "patches" / "stj_ext_patched" / "lib" / "TyprMd5.js",
    ROOT / "seed" / "lib" / "TyprMd5.js",
    ROOT.parent / "assets" / "lib" / "TyprMd5.js",   # 容器版源码树：src/../assets
    ROOT.parent / "stj_ext" / "lib" / "TyprMd5.js",
)
# 对照表同理：容器里 data/ 是挂载卷，首次启动由 entrypoint 播种；镜像内还留一份兜底。
TABLE_CANDIDATES = (
    DATA / "cxfont_table.json",
    ROOT / "seed" / "cxfont_table.json",
    ROOT.parent / "assets" / "cxfont_table.json",     # 容器版源码树：src/../assets
)

B64_RE = re.compile(r"base64,([A-Za-z0-9+/=]{4000,})")

DECODE_JS = """([table, b64, texts, key]) => {
  if (!window.Typr || !window.md5) return {error: 'Typr/md5 没注入成功'};
  // 码位 -> 明文字 的映射只跟 (字体, 对照表) 有关，跟 texts 无关。
  // 20881 个码位的 glyphToPath + JSON.stringify + md5 只跟 (字体, 对照表) 有关；
  // 一章测验会调 4 次（题干/选项各两遍），不缓存就是同一份映射算四遍。
  // 按字体指纹缓存在页面里，同一页只算一次。
  const cache = window.__brcCxMap || (window.__brcCxMap = {});
  let map = cache[key];
  if (!map) {
    const bin = atob(b64);
    const buf = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);
    const font = Typr.parse(buf)[0];
    map = {};
    for (let cp = 19968; cp < 40870; cp++) {
      let g;
      try { g = Typr.U.codeToGlyph(font, cp); } catch (e) { continue; }
      if (!g) continue;
      const k = md5(JSON.stringify(Typr.U.glyphToPath(font, g))).slice(24);
      if (table[k]) map[cp] = table[k];
    }
    // 只留最近一份，字体换掉时旧的不再有用（一页最多一两个字体）
    for (const k of Object.keys(cache)) delete cache[k];
    cache[key] = map;
  }
  const dec = (s) => (s || '').replace(/[\\s\\S]/g, (ch) => {
    const c = map[ch.charCodeAt(0)];
    return c ? String.fromCharCode(c) : ch;
  });
  return {mapped: Object.keys(map).length, out: texts.map(dec)};
}"""


def table_path() -> Path:
    for p in TABLE_CANDIDATES:
        if p.is_file():
            return p
    tried = "、".join(str(p) for p in TABLE_CANDIDATES)
    raise FileNotFoundError(
        f"找不到字体对照表 cxfont_table.json，已试：{tried}。"
        "修复：从 Windows 工程的 data/cxfont_table.json 拷过来（容器版在 assets/）。"
    )


@lru_cache(maxsize=1)
def table() -> dict[str, int]:
    raw = json.loads(table_path().read_text(encoding="utf-8"))
    # 键统一成 8 位小写 hex
    return {str(k).lower(): int(v) for k, v in raw.items()}


def lib_path() -> Path:
    """找到 TyprMd5.js 就返回路径，找不到抛带修复提示的错误。"""
    override = os.environ.get("BRC_TYPR_LIB")
    for p in ((Path(override),) if override else ()) + LIB_CANDIDATES:
        if p.is_file() and p.stat().st_size > 10_000:
            return p
    tried = "、".join(str(p) for p in LIB_CANDIDATES)
    raise FileNotFoundError(
        f"找不到 TyprMd5.js（Typr + md5，插件自带的 39 KB 库），已试：{tried}。"
        "修复：把扩展 lib/TyprMd5.js 复制到 data/lib/TyprMd5.js，或设 BRC_TYPR_LIB 指向它。"
    )


@lru_cache(maxsize=1)
def lib_js() -> str:
    return lib_path().read_text(encoding="utf-8", errors="replace")


async def _ensure_lib(frame) -> None:
    loaded = await frame.evaluate("() => !!(window.Typr && window.md5)")
    if not loaded:
        await frame.add_script_tag(content=lib_js())


async def decode_texts(frame, texts: list[str], html: str | None = None) -> list[str]:
    """在 frame 里把密文字符串还原成明文。html 用于找内嵌字体（默认取 frame 的 content）。"""
    if not texts:
        return []
    if html is None:
        html = await frame.content()
    m = B64_RE.search(html)
    if not m:
        return list(texts)
    await _ensure_lib(frame)
    b64 = m.group(1)
    # 映射缓存的键：同一份内嵌字体 -> 同一个键，页面里只算一次映射。
    key = hashlib.md5(b64.encode("ascii", "ignore")).hexdigest()[:16]
    res = await frame.evaluate(DECODE_JS, [table(), b64, list(texts), key])
    if isinstance(res, dict) and res.get("error"):
        raise RuntimeError(res["error"])
    from . import cxfix
    return [cxfix.fix(s) for s in res["out"]]
