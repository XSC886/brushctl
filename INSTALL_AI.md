# brushctl 容器版 · 安装指南（面向 AI 执行者）

> 目标读者：另一个 AI 或自动化系统。按顺序执行，每步都有**可验证的成功判据**。
> 不要跳过验证 —— 这项目最常见的失败都是「看起来启动了但浏览器起不来」。

> **公开仓库说明**：仓库不包含 `config.docker.yaml`、`src/data.seed/brushctl.sqlite3`
> 和 `src/data.seed/quiz_bank.json`（字体反混淆文件和扩展已随仓库提供）。
> 部署前先 `cp config.docker.example.yaml config.docker.yaml`；
> 未自备种子数据库 / 题库时 §6 的 ⑥ 会不通过，这是预期行为。

---

## 0. 事实基线（别猜，这些是实测值）

| 事项 | 值 |
|---|---|
| 镜像基础 | `mcr.microsoft.com/playwright:v1.65.2-noble` |
| 镜像总大小 | ≈ 2.6 GB（基础 2.4 GB + 依赖 150 MB + 扩展 24 MB + 种子 3.6 MB） |
| 容器内工作目录 | `/app` |
| 服务监听 | `0.0.0.0:8787` |
| 面板地址 | `http://127.0.0.1:8787/ui/`（compose 默认仅映射宿主机回环） |
| 健康检查 | `GET /api/stats` 返回含 `handlers` 和 `presets` 两个键的 JSON |
| 数据目录 | 容器内 `/app/data`（可用 `BRUSHCTL_DATA` 覆盖） |
| 种子目录 | 容器内 `/app/data.seed`（只读，首次启动才复制） |
| 配置文件 | 容器内 `/app/config.yaml`（由 `config.docker.yaml` 挂载而来） |
| 单槽位内存 | ≈ 700 MB（10 个 chrome 进程实测） |
| 视频播放 CPU | ≈ 0.11 核/槽位（实测，不是瓶颈） |
| **必须的 shm** | **2 GB**（默认 64 MB 会让 Chromium 崩） |

**硬件门槛**：

- CPU：x86_64（Intel J4105 / N 系列 / 大部分群晖 "+" 型号）。**armv7 不行** —— Playwright 没有 armv7 构建。
- 内存：≥ 8 GB 跑 2 槽位；4 GB 只能跑 1 槽位。
- 磁盘：≥ 10 GB 空闲（镜像 2.6 GB + 数据增长）。

---

## 1. 前置检查

```bash
uname -m                       # 期望 x86_64，若是 armv7l/aarch64 见 §7
docker --version               # 期望 20.10+
docker compose version         # 期望 v2.x（群晖 DSM 7.2 自带）
free -g | awk 'NR==2{print $2}'  # 期望 >= 8（GB）
df -h /volume1 | tail -1       # 期望可用 >= 10G
```

**全部满足才继续。** 任何一项不满足，跳到 §7 对号入座。

---

## 2. 解压放置

```bash
cd /volume1/docker            # 群晖推荐位置，换成你的共享文件夹
unzip brushctl-docker.zip
cd brushctl-docker
```

**判据**：

```bash
ls Dockerfile docker-compose.yml entrypoint.sh config.docker.yaml
# 四个都存在
```

---

## 3. 改成 NAS 绝对路径（推荐）

默认 compose 用的是相对路径 `./volumes/data`。改成共享文件夹的绝对路径，
这样在 File Station 里能看到、能单独备份。

编辑 `docker-compose.yml`，把：

```yaml
- ./volumes/data:/app/data
```

改成：

```yaml
- /volume1/docker/brushctl-data:/app/data
```

然后建目录：

```bash
sudo mkdir -p /volume1/docker/brushctl-data
sudo chmod 777 /volume1/docker/brushctl-data
```

**判据**：

```bash
grep -c "brushctl-data:/app/data" docker-compose.yml   # 输出 1
test -w /volume1/docker/brushctl-data && echo writable  # 输出 writable
```

> 不想改也行 —— 不挂卷时数据活在容器里，`docker compose down` 之后就没了。
> 只是不方便备份。

---

## 4. 构建

```bash
sudo docker compose build
```

**这一步会拉 2.4 GB 基础镜像**，视网络 5~30 分钟。中途失败直接重跑，
Docker 会复用已拉的层。

**判据**：

```bash
sudo docker images | grep brushctl
# 期望看到 brushctl  latest  <image_id>  ...  约 2.6GB
```

构建失败的常见原因见 §7.1。

---

## 5. 启动

```bash
sudo docker compose up -d
```

**判据 1 —— 容器在跑**：

```bash
sudo docker compose ps
# STATUS 应当是 Up (healthy) 或 Up (health: starting)
```

`health: starting` 是正常的，健康检查 `start_period` 是 60 秒。
等 90 秒后重查，必须变成 `healthy`。

**判据 2 —— 日志出现这几个关键行**：

```bash
sudo docker compose logs --tail=60
```

依次应当是：

```
[entrypoint] 首次启动，已铺种子数据: brushctl.sqlite3 quiz_bank.json cxfont_table.json font_fix.json lib/TyprMd5.js
[entrypoint] config   = /app/config.yaml
[entrypoint] data dir = /app/data
[entrypoint] deps ok
[entrypoint] chromium: /ms-playwright/chromium-XXXX/chrome-linux/chrome
[entrypoint] starting: python3 -m brushctl serve
INFO:     Uvicorn running on http://0.0.0.0:8787
```

**缺任何一行都是问题**，见 §7.2–§7.4。

**判据 3 —— 面板能通**：

```bash
curl -s http://127.0.0.1:8787/api/stats | head -c 200
# 应当是一段 JSON，含 "handlers" 和 "presets"
```

如果 `config.docker.yaml` 里设了 `server.token`，上面会返回 **401** ——
那是正常的（说明鉴权生效）。带上 token 再验：

```bash
curl -s -H "X-Brush-Token: <你的token>" http://127.0.0.1:8787/api/stats
```

---

## 6. 验收清单

按顺序执行，**每一条都必须通过**。

```bash
# ① 面板接口可访问
curl -fsS http://127.0.0.1:8787/api/stats >/dev/null && echo ok
# 期望：ok（配了 token 时用 /api/stats?token=你的口令）

# ② Chromium 真的存在
sudo docker exec brushctl python3 -c \
  "from playwright.sync_api import sync_playwright as s; \
   import contextlib; \
   p=s().start(); print(p.chromium.executable_path); p.stop()"
# 期望：/ms-playwright/chromium-XXXX/chrome-linux/chrome 且文件存在

# ③ 种子数据已就位
sudo docker exec brushctl ls -la /app/data/
# 期望看到 brushctl.sqlite3 / quiz_bank.json / cxfont_table.json / font_fix.json / lib/

# ④ 数据库能读
sudo docker exec brushctl python3 -c \
  "import sqlite3; c=sqlite3.connect('/app/data/brushctl.sqlite3'); \
   print(c.execute('PRAGMA integrity_check').fetchone()[0])"
# 期望：ok

# ⑤ 扩展已打补丁
sudo docker exec brushctl python3 -c \
  "import json,pathlib; \
   m=json.loads(pathlib.Path('/app/patches/stj_ext_patched/manifest.json').read_text()); \
   print('brcBridge' in json.dumps(m))"
# 期望：True

# ⑥ 题库有内容
sudo docker exec brushctl python3 -c \
  "import json,pathlib; \
   d=json.loads(pathlib.Path('/app/data/quiz_bank.json').read_text()); \
   print(len(d))"
# 期望：>= 1（种子带 704 条）
```

---

## 7. 故障对照表

### 7.1 构建失败

| 报错 | 原因 | 处理 |
|---|---|---|
| `failed to resolve source metadata` | 拉不到 `mcr.microsoft.com` | 换镜像源，或先在别处 `docker pull` 再 `docker save/load` |
| `no matching manifest for linux/arm/v7` | 机器是 armv7 | **不支持**，换机器或用 qemu（极慢，不推荐） |
| 磁盘不足 | 基础镜像 + 层缓存 ≈ 5 GB | 先 `docker system prune -a` |

### 7.2 日志里没有 `[entrypoint]` 开头的行

容器根本没跑到 entrypoint。看：

```bash
sudo docker compose logs | head -30
```

- `exec format error` → 架构不对（见 §7.1）
- 什么都没有 → entrypoint 权限问题，`RUN chmod +x /entrypoint.sh` 没生效，重建镜像

### 7.3 日志停在 `[entrypoint] deps ok` 之前

依赖没装上。看具体缺什么：

```bash
sudo docker exec brushctl python3 -c "import fastapi" 2>&1
```

缺包说明 build 时 pip 静默失败了，重跑 `docker compose build --no-cache`。

### 7.4 `Executable doesn't exist at /ms-playwright/...`

**最常见**：镜像里的 Chromium 版本和 pip 装的 `playwright` 版本不一致。

核对两处版本号必须完全相同：

```bash
grep "^FROM" Dockerfile                          # 例：v1.65.2-noble
grep "^playwright==" requirements.docker.txt     # 必须是 1.65.2
```

不一致就不能改其中一边 —— 两个一起改，或都用默认值重建。

### 7.5 容器起来但浏览器启动崩（`Tab crashed` / `Target closed`）

`/dev/shm` 太小。验证：

```bash
sudo docker inspect brushctl | grep -i shm
# 期望 "ShmSize": 2147483648（2 GB）
```

不是 2 GB 就是 compose 里的 `shm_size: 2gb` 没生效。群晖 Container Manager
的图形界面可能忽略这一行 —— 用 SSH 跑 `docker compose` 更可靠。

兜底：`config.docker.yaml` 里已经有 `--disable-dev-shm-usage`，
但那个只是降级方案，`shm_size` 该给还是要给。

### 7.6 面板打不开 / 401

| 现象 | 原因 |
|---|---|
| 连接被拒 | 端口没映射。`docker port brushctl` 期望看到 `8787/tcp -> 0.0.0.0:8787` |
| 401 Unauthorized | 配了 `server.token`。URL 加 `?token=xxx`，或清空配置里的 token |
| 能开但没有数据 | 挂载的 data 目录是空的新目录，且种子没铺成功。清空后重启 |

### 7.7 「打开浏览器」打不开或没画面

- 学习者有排队或运行中的任务时会拒绝打开，先等任务结束。
- 同时只允许一个浏览会话，先关掉已有窗口。
- 查看 `GET /api/browse` 的状态和提示，容器日志里搜 `[browse]` 看启动/关闭错误。

### 7.8 内存一直涨 / 容器被 OOM 杀

```bash
sudo docker stats brushctl --no-stream
```

2 槽位稳定在 1.5~2.5 GB。持续超 4 GB 说明有页面没释放：

```bash
sudo docker compose restart
```

如果重启后很快又涨上去，把 `config.docker.yaml` 里 `farm.slots` 调到 1 观察。

---

## 8. 数据与种子语义（改配置前必读）

镜像里带种子数据，**只在目标文件不存在时复制**：

```sh
[ -f "$SEED_DIR/$f" ] && [ ! -f "$DATA_DIR/$f" ] && cp ...
```

推论：

| 操作 | 结果 |
|---|---|
| 首次启动 | 铺种子（数据库/题库/字体表） |
| 重启 / 重建容器 | **跳过**，你的数据保留 |
| 清空 `volumes/data` 后重启 | 重新铺种子（回到出厂状态） |
| 不挂卷 | 数据在容器里，`down` 之后丢失 |

**不要**为了「更新种子」而删数据目录 —— 那会把用户扫的题库一起清掉。

数据库那份是 SQLite **在线备份 API** 导出的快照，不是直接 `cp` 的
`.sqlite3`（后者会漏 WAL 里未 checkpoint 的事务）。自己换种子时也要这么做：

```bash
python3 -c "import sqlite3; \
  a=sqlite3.connect('old.sqlite3'); b=sqlite3.connect('new.sqlite3'); \
  a.backup(b); b.close(); a.close()"
```

---

## 9. 端口与网络

| 端口 | 用途 | 对外 |
|---|---|---|
| 8787 | 面板 / API | 仅宿主机回环（compose 默认 `127.0.0.1`） |

服务监听 `0.0.0.0`，但 compose 默认只映射宿主机 `127.0.0.1:8787`。
要经反向代理或局域网访问，请自行调整映射，并**必须**设 `server.token`。

---

## 10. 运维命令速查

```bash
sudo docker compose ps                     # 状态
sudo docker compose logs -f --tail=100     # 日志
sudo docker compose restart                # 改配置后
sudo docker compose up -d --build          # 改代码后
sudo docker compose down                   # 停（保留数据）
sudo docker stats brushctl --no-stream     # 资源占用

# 备份
sudo tar czf brushctl-$(date +%Y%m%d).tar.gz \
    -C /volume1/docker brushctl-data

# 恢复
sudo tar xzf brushctl-XXXX.tar.gz -C /volume1/docker
sudo docker compose restart
```

---

## 11. 导出到另一台机器

```bash
# 源机器
sudo docker save brushctl:latest -o brushctl.tar    # ≈ 2.6 GB

# 目标机器
sudo docker load -i brushctl.tar
sudo docker run -d --name brushctl \
  -p 8787:8787 \
  --shm-size=2gb \
  --memory=5g \
  --restart unless-stopped \
  -v /volume1/docker/brushctl-data:/app/data \
  brushctl:latest
```

**`--shm-size=2gb` 不能漏**。用 `docker run` 时 compose 的 `shm_size` 不生效，
必须显式给。

---

## 12. 本指南不覆盖的内容

- 从源码运行（见 `entrypoint.sh` 与 `src/brushctl/__main__.py`）
- 功能层行为（各功能对应文件见 `FILES.md` 与源码注释）

安装问题的判断顺序：**构建 → 依赖 → Chromium → shm → 端口 → 数据**。
每一步都有上面给出的可验证判据，按顺序卡住的位置就是问题所在。
