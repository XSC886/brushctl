"""fkey 签名 —— 逆向自扩展 @utils/sign（模块 f9rpk）。

原始 JS：
    let t = (+new Date / 1e3).toFixed();          // 秒级时间戳字符串
    e.ftime = t;
    let r = Object.keys(e);
    r.sort(new Intl.Collator().compare);           // 按 key 排序
    let n = "";
    r.forEach(k => { n += e[k]; });                // 只拼 value，不含 key 名
    n += "MI#!01LVXHG2de!A";                       // 固定盐
    return { ftime: t, fkey: md5(n) };

注意：
  * 参与签名的是「业务参数 + ftime」，不含 fkey 自身，也不含 vc。
  * JS 字符串拼接会隐式 toString，数字 1181 -> "1181"，布尔 -> "true"。
  * 校验方式：抓一条真实请求，用同样入参复算，字节必须一致。
"""
from __future__ import annotations

import hashlib
import time
from typing import Any, Mapping

SALT = "MI#!01LVXHG2de!A"


def _js_str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else repr(v)
    if isinstance(v, (dict, list)):
        import json
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    return str(v)


def sign(payload: Mapping[str, Any], ftime: str | None = None) -> dict[str, str]:
    """返回 {'ftime': ..., 'fkey': ...}，调用方把它合并进请求参数。"""
    ftime = ftime or str(int(time.time()))
    data = {**payload, "ftime": ftime}
    raw = "".join(_js_str(data[k]) for k in sorted(data)) + SALT
    return {"ftime": ftime, "fkey": hashlib.md5(raw.encode("utf-8")).hexdigest()}


def verify(payload: Mapping[str, Any], ftime: str, fkey: str) -> bool:
    return sign(payload, ftime)["fkey"] == fkey