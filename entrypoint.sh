#!/bin/sh
# 容器入口：种子数据 → 目录与权限 → 配置 → 依赖自检 → 起服务。
#
# 不调 `brushctl start`（那条路会 spawn 一个脱离父进程的 pythonw.exe，
# 是给 Windows 桌面用的）。容器里直接 `brushctl serve` 在前台跑，
# 由 docker 管生命周期，日志直接进 docker logs。

set -e

DATA_DIR="${BRUSHCTL_DATA:-/app/data}"
SEED_DIR="${BRUSHCTL_SEED:-/app/data.seed}"
CONFIG="${BRUSHCTL_CONFIG:-/app/config.yaml}"

log() { echo "[entrypoint] $*"; }

# ---------------------------------------------------------------- 目录
mkdir -p "$DATA_DIR/lib" "$DATA_DIR/profiles"

# ---------------------------------------------------------------- 残留清理
# 上一次没退干净的 Chromium 会留下 profile 锁（SingletonLock）和孤儿进程，之后
# 每次「打开浏览器」都报 "Opening in existing browser session"，必须手工清才能恢复。
# 容器刚启动时不可能有正常会话在跑，所以这里可以放心清。
cleaned=""
for d in "$DATA_DIR"/profiles/*/; do
    [ -d "$d" ] || continue
    for f in SingletonLock SingletonSocket SingletonCookie; do
        # SingletonLock 是符号链接，进程死后会变成悬空链接：-e 对悬空链接返回 false，
        # 必须再判一次 -L，否则清不掉（实测踩过）。
        if [ -e "$d$f" ] || [ -L "$d$f" ]; then
            rm -f "$d$f" 2>/dev/null && cleaned="$cleaned $f"
        fi
    done
done
pkill -f 'chrome-linux64/chrome' 2>/dev/null && cleaned="$cleaned chrome"
[ -n "$cleaned" ] && log "清理上次残留:$cleaned"
true

# ---------------------------------------------------------------- 种子数据
# 镜像里带了一份初始数据（数据库 / 题库 / 字体表）。**只在目标文件不存在时**
# 才复制 —— 否则每次重启都会把你积累的题库和账号覆盖回出厂状态。
#
# 想强制重置的话：把 volumes 里的 data 目录清空再重启。
if [ -d "$SEED_DIR" ]; then
    copied=""
    for f in brushctl.sqlite3 quiz_bank.json cxfont_table.json font_fix.json; do
        if [ -f "$SEED_DIR/$f" ] && [ ! -f "$DATA_DIR/$f" ]; then
            cp "$SEED_DIR/$f" "$DATA_DIR/$f"
            copied="$copied $f"
        fi
    done
    if [ -f "$SEED_DIR/lib/TyprMd5.js" ] && [ ! -f "$DATA_DIR/lib/TyprMd5.js" ]; then
        cp "$SEED_DIR/lib/TyprMd5.js" "$DATA_DIR/lib/"
        copied="$copied lib/TyprMd5.js"
    fi
    if [ -n "$copied" ]; then
        log "首次启动，已铺种子数据:$copied"
    else
        log "数据已存在，跳过种子（不清空 $DATA_DIR 就不会覆盖）"
    fi
fi


# 群晖挂载过来的目录属主常常是 root（容器内也是 root，写得进），
# 但如果你在 NAS 上改成别的 uid 跑，这里就不硬 chown —— 只在明显不可写时报错。
if ! touch "$DATA_DIR/.write_test" 2>/dev/null; then
    log "ERROR: $DATA_DIR 不可写。检查群晖共享文件夹权限，或给容器加 PUID/PGID。"
    exit 1
fi
rm -f "$DATA_DIR/.write_test"

# ---------------------------------------------------------------- 配置
if [ ! -f "$CONFIG" ]; then
    if [ -f /app/config.example.yaml ]; then
        cp /app/config.example.yaml "$CONFIG"
        log "没找到 $CONFIG，已从 config.example.yaml 复制一份"
    else
        log "ERROR: 缺 $CONFIG，也没找到 config.example.yaml"
        exit 1
    fi
fi

# Farm 的路径全部改成容器内的绝对路径 —— 别指望 cwd。`config.py` 里的
# `_abs()` 是按**配置文件所在目录**解析相对路径的，所以这里只要保证
# config.yaml 里的相对路径最后落在 /app/data 下就行。config.docker.yaml
# 里已经写成 `./data/...`，而 config.yaml 就在 /app，正好对上。
log "config   = $CONFIG"
log "data dir = $DATA_DIR"

# ---------------------------------------------------------------- 依赖自检
python3 - <<'PY' || { log "ERROR: Python 依赖不完整"; exit 1; }
import importlib.util, sys
need = ("fastapi", "uvicorn", "httpx", "pydantic", "playwright", "yaml", "cryptography")
missing = [m for m in need if not importlib.util.find_spec(m)]
if missing:
    print("missing:", missing)
    sys.exit(1)
print("deps ok")
PY

# 浏览器自检：官方镜像里 Chromium 在 /ms-playwright，和 playwright 版本对应。
# 这里不强制 `playwright install` —— 镜像里已经有，重装反而会去联网。
python3 - <<'PY' || log "WARN: 没找到 Chromium，首次启动可能报 Executable doesn't exist"
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    print("chromium:", p.chromium.executable_path)
PY

log "starting: python3 -m brushctl serve"
exec python3 -m brushctl serve
