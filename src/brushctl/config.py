"""全局配置：config.yaml -> pydantic 对象，单例。

所有模块只依赖这里，不读环境变量、不读 argv。
"""
from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from tempfile import NamedTemporaryFile
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field


class ServerCfg(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8787
    token: str = ""
    # 面板默认要 token（局域网里谁都能打开面板太危险）。
    # 自家 NAS 想让新设备（手机/平板）直接打开、不弹口令时，设 open: true。
    open: bool = False
    autostart: bool = True   # 关掉可只跑网关/API，不起浏览器


class DbCfg(BaseModel):
    path: str = "./data/brushctl.sqlite3"


class FarmCfg(BaseModel):
    extension_dir: str = "./patches/stj_ext_patched"
    slots: int = 4
    headless: bool = True
    stealth: bool = True
    profile_root: str = "./data/profiles"
    locale: str = "zh-CN"
    timezone: str = "Asia/Shanghai"
    chromium_args: list[str] = Field(default_factory=list)

    def resolved_args(self) -> list[str]:
        return [a.format(extension_dir=self.extension_dir) for a in self.chromium_args]


class PoolCfg(BaseModel):
    max_rotate: int = 3
    on_quota_exhausted: Literal["daily_reset", "cooldown"] = "daily_reset"
    cooldown_minutes: int = 60
    lease_ttl_seconds: int = 90


class SchedulerCfg(BaseModel):
    poll_interval: float = 2.0
    max_attempts: int = 3
    task_lease_seconds: int = 1800
    learner_gap_seconds: int = 30
    # 同一平台同时只跑一个任务。默认关：每个槽位已经带了不同的 UA/视口指纹，
    # 两个账号可以并行。只有实测发现互相踢（日志 played 整齐停在 115 秒）才打开。
    platform_exclusive: bool = False


class DxstCfg(BaseModel):
    """搜题酱接口常量，reverse 自 v1.18.1。"""
    api_host: str = "https://www.daxuesoutijiang.com"
    api_college_host: str = "https://www.daxuesoutijiang.com"
    app_id: str = "collegepcpi"
    vcname: str = "1.18.1"
    vc: int = 1181
    os: str = "win"
    source_app_id: str = "edge"


class Config(BaseModel):
    server: ServerCfg = ServerCfg()
    db: DbCfg = DbCfg()
    farm: FarmCfg = FarmCfg()
    pool: PoolCfg = PoolCfg()
    scheduler: SchedulerCfg = SchedulerCfg()
    dxst: DxstCfg = DxstCfg()


def _abs(base: Path, p: str) -> str:
    q = Path(p)
    return str(q if q.is_absolute() else (base / q).resolve())


def _project_root() -> Path:
    """项目根目录（`brushctl` 包的上一级，`config.yaml` 就放在那里）。"""
    return Path(__file__).resolve().parent.parent


def config_path() -> Path:
    """当前配置文件的实际路径（config.yaml 或 BRUSHCTL_CONFIG 指定的那个）。

    ⚠️ 默认值按**项目根**解析，不按 cwd。以前写死相对路径 `config.yaml`，
    于是从别的目录启动（计划任务、`python -m brushctl` 的 cwd 不同）时：
    读不到真配置 → 用全套默认值；`get_config()` 里的 `_abs` 又按当前 cwd
    展开 `./data/...` → **在当前 cwd 悄悄新建一个空库**，用户看到的是
    「所有任务都没了」。现在按项目根，跟 cwd 无关。
    """
    env = os.environ.get("BRUSHCTL_CONFIG")
    if env:
        p = Path(env)
        return p if p.is_absolute() else (Path.cwd() / p).resolve()
    return _project_root() / "config.yaml"


@lru_cache(maxsize=1)
def get_config(path: str | None = None) -> Config:
    f = Path(path) if path else config_path()
    raw: dict[str, Any] = {}
    if f.exists():
        raw = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
    cfg = Config(**raw)
    # 相对路径一律相对**配置文件**所在目录展开。以前配置文件不存在时退回
    # `Path.cwd()`，于是「配置没找到」会静默变成「在当前目录新建一套 data/」，
    # 用户看到的是任务全空、题库全空，却没有任何报错。
    base = f.parent.resolve()
    cfg.db.path = _abs(base, cfg.db.path)
    cfg.farm.extension_dir = _abs(base, cfg.farm.extension_dir)
    cfg.farm.profile_root = _abs(base, cfg.farm.profile_root)
    Path(cfg.db.path).parent.mkdir(parents=True, exist_ok=True)
    Path(cfg.farm.profile_root).mkdir(parents=True, exist_ok=True)
    return cfg


def save_config(cfg: Config, path: str | Path | None = None) -> Path:
    """把内存里的配置写回 yaml。

    为什么要有这个：只改内存单例的话，界面显示「已保存」，重启后又变回 yaml
    里的老值，用户会以为设置丢了。

    **不整份重写**（`yaml.safe_dump` 会把 config.yaml 里所有中文注释吃掉，
    而这个项目的注释就是文档）。做法是逐行定位 `section.key:`，只替换冒号后面
    的值，行尾注释保留；找不到对应行才退回「追加一段」。
    """
    f = Path(path) if path else config_path()
    updates = [
        # token 一律走 `json.dumps`：它产出的就是一个合法的 YAML 双引号标量
        # （JSON 是 YAML 1.2 flow scalar 的子集），`\n`、`"`、`\\`、`#`、
        # 纯数字 `123456` 全都能原样 round-trip。以前用
        # `yaml.safe_dump(...)` 的结果直接拼，纯字母不加引号、纯数字被读成 int，
        # 于是 `token: s3cret` 与 `token: "s3cret"` 混着出现。
        ("server", "token", json.dumps(cfg.server.token or "", ensure_ascii=False)),
        ("farm", "slots", str(int(cfg.farm.slots))),
        ("farm", "headless", "true" if cfg.farm.headless else "false"),
        ("scheduler", "platform_exclusive",
         "true" if cfg.scheduler.platform_exclusive else "false"),
        ("scheduler", "task_lease_seconds", str(int(cfg.scheduler.task_lease_seconds))),
        # 下面这些以前不落盘：界面上改完显示「已保存」，重启后又回老值。
        ("scheduler", "max_attempts", str(int(cfg.scheduler.max_attempts))),
        ("scheduler", "poll_interval", f"{float(cfg.scheduler.poll_interval):g}"),
        ("pool", "max_rotate", str(int(cfg.pool.max_rotate))),
        ("pool", "lease_ttl_seconds", str(int(cfg.pool.lease_ttl_seconds))),
        ("pool", "cooldown_minutes", str(int(cfg.pool.cooldown_minutes))),
        ("pool", "on_quota_exhausted", str(cfg.pool.on_quota_exhausted)),
    ]
    text = f.read_text(encoding="utf-8") if f.exists() else ""
    lines = text.splitlines()
    for section, key, val in updates:
        if not _set_yaml_key(lines, section, key, val):
            _insert_yaml_key(lines, section, key, val)
    content = "\n".join(lines).rstrip("\n") + "\n"
    f.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", newline="", dir=f.parent,
                            prefix=f".{f.name}.", suffix=".tmp", delete=False) as tmp:
        tmp.write(content)
        tmp_path = Path(tmp.name)
    try:
        yaml.safe_load(tmp_path.read_text(encoding="utf-8"))
        tmp_path.replace(f)
    finally:
        tmp_path.unlink(missing_ok=True)
    return f


_KEY_RE = re.compile(r"^(?P<indent>[ \t]+)(?P<key>[A-Za-z0-9_]+):(?P<rest>.*)$")


def _yaml_comment_index(value: str) -> int:
    """找 value 里「行尾注释」的起始下标；没有注释返回 -1。

    ⚠️ 以前这里写成 `char == "\\\\"`（Python 里是两个反斜杠），跟单字符
    永远不相等 —— 转义处理整段是死的。于是 `token: "ab\\"#c"` 这种带转义
    引号的值会在 `#` 处被截断，写回去就少了一半。
    """
    quote = ""
    escaped = False
    for i, char in enumerate(value):
        if escaped:
            escaped = False
        elif quote == '"' and char == "\\":
            escaped = True
        elif quote and char == quote:
            quote = ""
        elif not quote and char in ("'", '"'):
            quote = char
        elif not quote and char == "#" and (i == 0 or value[i - 1].isspace()):
            return i
    return -1


def _set_yaml_key(lines: list[str], section: str, key: str, val: str) -> bool:
    """在 lines 里就地改 `section.key` 的值，保留行尾注释与注释列。改到返回 True。

    只处理「顶格 section + 缩进一层的 key」这一种结构，够覆盖 config.yaml。
    """
    cur = ""
    for i, ln in enumerate(lines):
        if ln and not ln[0].isspace() and ln.rstrip().endswith(":"):
            cur = ln.strip().rstrip(":")
            continue
        if cur != section:
            continue
        m = _KEY_RE.match(ln)
        if not m or m.group("key") != key:
            continue
        rest = m.group("rest")
        idx = _yaml_comment_index(rest)
        comment = rest[idx:] if idx >= 0 else ""
        if comment:
            # 保对齐：注释原来在整行的第几列，改完还在第几列
            col = len(m.group("indent")) + len(key) + 1 + idx
            head = f"{m.group('indent')}{key}: {val}"
            lines[i] = head.ljust(max(len(head) + 1, col)) + comment
        else:
            lines[i] = f"{m.group('indent')}{key}: {val}"
        return True
    return False


def _insert_yaml_key(lines: list[str], section: str, key: str, val: str) -> None:
    """section 里没有这个 key 时插到该 section 的最后一行之后（不是文件末尾）。

    用 `lines.append(...)` 会把新键落到最后一个 section（dxst）里，
    下次读配置时它就成了 `dxst.platform_exclusive` —— 静默丢失。
    """
    head = f"{section}:"
    start = next((i for i, ln in enumerate(lines) if ln.strip() == head), None)
    if start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend([head, f"  {key}: {val}"])
        return
    end = len(lines)
    for i in range(start + 1, len(lines)):
        ln = lines[i]
        if ln and not ln[0].isspace():
            end = i
            break
    lines.insert(end, f"  {key}: {val}")
