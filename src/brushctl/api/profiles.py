"""浏览器档案（profile）体积统计与缓存清理。

为什么要有这个：每个槽位、每个可视化浏览窗口、每次登录向导都是一个独立的
Chromium 用户目录，里面**绝大部分是缓存**（Cache / Code Cache / GPUCache /
Crashpad …），真正的登录态（Cookies、Local Storage、Login Data）只占很小一块。
刷课刷久了这些目录能到 GB 级，占盘又没有任何用处，所以给面板一个「看体积 +
清缓存」的入口，而不是让人自己去翻 data/profiles。

两条安全边界：
  * 只删 `CACHE_DIRS` 里点名的纯缓存目录，登录态一律不碰；
  * 正在被浏览器占用的档案拒绝操作（Windows 上文件被 mmap 着，删也会删一半）。
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from ..config import get_config

# 纯缓存目录名。清掉之后 Chromium 会自己重建；登录态在 Default 下的其它地方，
# 不在这份名单里，所以清缓存不会把人踢下线。
CACHE_DIRS = (
    "Cache",
    "Code Cache",
    "GPUCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "GraphiteDawnCache",
    "ShaderCache",
    "GrShaderCache",
    "component_crx_cache",
    "extensions_crx_cache",
    "Crashpad",
    "Safe Browsing",
    "Service Worker",
    "OptimizationGuideModelsManifest",
)

# 反复刷新概览时不必每次都走一遍磁盘：整棵 data/profiles 实测 0.1 秒 / 1.2 GB，
# 面板 3 秒一轮照样能把磁盘打满，所以给个短 TTL 快照。
TTL = 20.0
_SNAP: tuple[float, dict[str, Any]] | None = None
# 面板的并发请求（多开标签页、概览+设置页同时刷）会同时走到 `_scan()`。
# 没有这把锁时两次 os.walk 会并行把同一棵树走两遍（1.4 GB / 7 千文件 × 2），
# 也会让 `_SNAP` 出现「读到半个 dict」的写-读竞争。
_SNAP_LOCK = threading.Lock()


def roots() -> tuple[Path, Path]:
    """(槽位/浏览档案根, 登录向导档案根)。"""
    root = Path(get_config().farm.profile_root)
    return root, root.parent / "logins"


def _du(path: Path) -> tuple[int, int, float]:
    """(总字节, 文件数, 最新 mtime)。读不到的条目直接跳过，不抛。"""
    total = files = 0
    newest = 0.0
    for dirpath, _dirnames, filenames in os.walk(path, onerror=lambda _e: None):
        for name in filenames:
            try:
                st = os.stat(os.path.join(dirpath, name))
            except OSError:
                continue
            total += st.st_size
            files += 1
            if st.st_mtime > newest:
                newest = st.st_mtime
    try:
        newest = max(newest, path.stat().st_mtime)
    except OSError:
        pass
    return total, files, newest


def _cache_targets(path: Path) -> list[Path]:
    """这个档案下所有「纯缓存」目录（顶层 + Default 下）。"""
    out: list[Path] = []
    for base in (path, path / "Default"):
        for name in CACHE_DIRS:
            p = base / name
            if p.is_dir():
                out.append(p)
    return out


def _cache_size(path: Path) -> tuple[int, int]:
    total = files = 0
    for p in _cache_targets(path):
        b, f, _m = _du(p)
        total += b
        files += f
    return total, files


def _entry(path: Path, kind: str, in_use: dict[str, str]) -> dict[str, Any]:
    total, files, newest = _du(path)
    cache_bytes, cache_files = _cache_size(path)
    return {
        "name": path.name,
        "kind": kind,
        "path": str(path),
        "bytes": total,
        "files": files,
        "cache_bytes": cache_bytes,
        "cache_files": cache_files,
        "mtime": newest,
        "in_use": in_use.get(path.name, ""),
    }


def list_profiles(in_use: dict[str, str] | None = None) -> dict[str, Any]:
    """列出全部档案，按体积倒序。`in_use` 是 name -> 占用原因。

    体积统计走 TTL 快照：整棵 data/profiles 现在是 1.4 GB / 7 千多个文件，
    概览页每 3 秒刷一次的话光 os.walk 就把磁盘打满了。占用状态不进快照 ——
    它变得比体积快，且算起来只是遍历几个内存里的 dict。
    """
    global _SNAP
    in_use = in_use or {}
    with _SNAP_LOCK:
        if _SNAP is None or _now() - _SNAP[0] >= TTL:
            _SNAP = (_now(), _scan())
        out = dict(_SNAP[1])
    items = [dict(i, in_use=in_use.get(i["name"], "")) for i in out["items"]]
    out["items"] = items
    return out


def _scan() -> dict[str, Any]:
    root, logins = roots()
    items: list[dict[str, Any]] = []
    for base, kind in ((root, "profile"), (logins, "login")):
        if not base.exists():
            continue
        try:
            children = sorted(base.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or child.name.startswith("."):
                continue
            items.append(_entry(child, kind, {}))
    items.sort(key=lambda x: -x["bytes"])
    return {
        "root": str(root),
        "logins": str(logins),
        "count": len(items),
        "total_bytes": sum(i["bytes"] for i in items),
        "cache_bytes": sum(i["cache_bytes"] for i in items),
        "items": items,
    }


def invalidate() -> None:
    global _SNAP
    with _SNAP_LOCK:
        _SNAP = None


def clean(names: list[str], mode: str = "cache",
          in_use: dict[str, str] | None = None) -> dict[str, Any]:
    """清缓存（mode='cache'）或整个删掉档案（mode='all'）。

    `all` 会连登录态一起删 —— 那是「这个槽位登的号不对了」时的补救手段，
    Chromium 目录整个重建，下次用要重新登录。
    """
    global _SNAP
    in_use = in_use or {}
    wanted = {str(n) for n in (names or []) if str(n).strip()}
    if not wanted:
        return {"mode": mode, "freed": 0, "ok": [], "failed": [{"name": "*", "err": "没有指定档案"}]}
    if mode not in ("cache", "all"):
        return {"mode": mode, "freed": 0, "ok": [],
                "failed": [{"name": "*", "err": f"未知模式 {mode}"}]}
    root, logins = roots()
    ok: list[str] = []
    failed: list[dict[str, str]] = []
    freed = 0
    for base in (root, logins):
        if not base.exists():
            continue
        for child in sorted(base.iterdir()):
            if not child.is_dir() or child.name not in wanted:
                continue
            why = in_use.get(child.name)
            if why:
                failed.append({"name": child.name, "err": f"正在使用：{why}"})
                continue
            try:
                if mode == "all":
                    size, _f, _m = _du(child)
                    shutil.rmtree(child, ignore_errors=True)
                    child.mkdir(parents=True, exist_ok=True)
                    freed += size
                else:
                    for p in _cache_targets(child):
                        size, _f, _m = _du(p)
                        shutil.rmtree(p, ignore_errors=True)
                        if p.exists():          # 还有文件被占着，rmtree 会静默留在原地
                            raise OSError(f"{p.name} 没删干净，可能有进程正占用")
                        freed += size
                ok.append(child.name)
            except Exception as exc:  # noqa: BLE001 单个档案失败不该带崩整批
                failed.append({"name": child.name, "err": str(exc)})
    with _SNAP_LOCK:
        _SNAP = None
    missing = wanted - {i["name"] for i in failed} - set(ok)
    for name in sorted(missing):
        failed.append({"name": name, "err": "找不到这个档案"})
    return {"mode": mode, "freed": freed, "ok": ok, "failed": failed}


def _now() -> float:
    return time.time()
