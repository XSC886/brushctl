# 学习通多账号刷课任务序列

> BrushCtl 容器版 · 多账号后台刷课 / 解题编排器（群晖 / Linux Docker）

<p align="center">
  <img src="docs/screenshots/mobile-overview.png" width="30%" alt="概览">
  <img src="docs/screenshots/mobile-courses.png" width="30%" alt="课程">
  <img src="docs/screenshots/mobile-tasks.png" width="30%" alt="任务">
</p>
<p align="center">
  <img src="docs/screenshots/mobile-learners.png" width="30%" alt="学习者">
  <img src="docs/screenshots/mobile-pool.png" width="30%" alt="号池">
  <img src="docs/screenshots/mobile-settings.png" width="30%" alt="系统设置">
</p>

---

## 仓库说明（不随仓库分发的内容）

公开仓库里**不包含**以下内容，需要自行准备：

| 内容 | 说明 |
|---|---|
| `config.docker.yaml` | 首次使用先 `cp config.docker.example.yaml config.docker.yaml`（真实口令不要提交到仓库） |
| `src/data.seed/brushctl.sqlite3`、`src/data.seed/quiz_bank.json` | 种子数据库（含账号登录态）和题库，不随仓库提供。没有它们也能启动（首次启动自动建空库、题库从零开始）；需要预置时把文件放进该目录 |

已打补丁的搜题酱扩展 `src/patches/stj_ext_patched/`，以及章节测验字体反混淆文件
`src/data.seed/cxfont_table.json`、`font_fix.json`、`lib/TyprMd5.js` **随仓库提供**。

---

## 一、目录结构

```
brushctl-docker/
├── Dockerfile                 Playwright noble 基础镜像 + Python 依赖
├── docker-compose.yml         群晖上直接用的编排文件
├── requirements.docker.txt    容器用依赖清单
├── entrypoint.sh              容器入口：自检 → 起 serve
├── config.docker.yaml         配置模板（会被挂载成容器里的 /app/config.yaml）
├── .dockerignore
├── src/                       源码
│   ├── brushctl/
│   ├── data.seed/             种子数据（数据库快照 / 题库 / 字体表，3.6 MB）
│   │   ├── brushctl.sqlite3
│   │   ├── quiz_bank.json
│   │   ├── cxfont_table.json
│   │   ├── font_fix.json
│   │   └── lib/TyprMd5.js
│   ├── patches/
│   │   └── stj_ext_patched/   搜题酱扩展（已打补丁，24 MB）
│   ├── tests/
│   ├── pyproject.toml
│   └── requirements.txt
└── volumes/
    ├── data/                  数据库 / 题库 / profile（挂到容器 /app/data）
    └── profiles/
```

---

## 二、运行资源

### 为什么槽位只能 2

单槽位实测约 **700 MB**（10 个 chrome 进程），服务本体 106 MB：

```
4 槽位 = 2.9 GB 空载 / 4.8 GB 峰值  → 8 GB NAS 会 OOM
2 槽位 = 1.5 GB 空载 / 2.5 GB 峰值  → 安全
```

CPU 方面视频播放只占 **0.11 核**（实测），2 槽位并行很轻松。
真正吃 CPU 的是页面导航，J4105 上 2 槽位够用，3 槽位峰值会很紧。

---

## 三、群晖部署

### 前置条件

- DSM 7.2，已装 **Container Manager**
- 机型是 x86_64（J4105 / N系列 / 大部分 "+" 型号都是）
  - armv7 老机型（如 DS218）不行：Playwright 没有 armv7 的构建
- NAS 内存 ≥ 8 GB

### 步骤 A：SSH 方式（推荐）

```bash
# 1. 把整个 brushctl-docker 目录上传到 NAS，例如
#    /volume1/docker/brushctl-docker

# 2. 进目录
cd /volume1/docker/brushctl-docker

# 3. 准备配置文件（首次）
cp config.docker.example.yaml config.docker.yaml
# 需要局域网/外网访问时，编辑 config.docker.yaml 设置 server.token

# 4. 编辑 compose，把 volumes 换成 NAS 的绝对路径（可选但推荐）
#    把这一行：
#      - ./volumes/data:/app/data
#    改成：
#      - /volume1/docker/brushctl-data:/app/data
sudo vi docker-compose.yml

# 5. 建目录并给权限（容器内是 root，这里只要有写权限即可）
sudo mkdir -p /volume1/docker/brushctl-data
sudo chmod 777 /volume1/docker/brushctl-data

# 6. 构建并启动（第一次要拉 ~2.4 GB 基础镜像，慢）
sudo docker compose up -d --build

# 7. 看日志
sudo docker compose logs -f --tail=50
```

启动成功的标志：

```
[entrypoint] config   = /app/config.yaml
[entrypoint] data dir = /app/data
[entrypoint] deps ok
[entrypoint] chromium: /ms-playwright/chromium-xxx/chrome-linux/chrome
[entrypoint] starting: python3 -m brushctl serve
INFO:     Uvicorn running on http://0.0.0.0:8787
```

### 步骤 B：Container Manager 图形界面

1. **Container Manager → 项目 → 新增**
2. 项目名称：`brushctl`
3. 路径：选上传的 `brushctl-docker` 目录
4. 来源：**使用现有的 docker-compose.yml**
5. 点「下一步」→ 完成（它会自动构建）

### 打开面板

```
http://<NAS的IP>:8787/ui/
```

如果配了 `server.token`，第一次打开要带 `?token=你的口令`。

默认 compose 只把端口绑在宿主机 `127.0.0.1:8787`，局域网或外网访问请走现有反向代理，或自行修改端口映射并设置 `token`。

---

## 四、首次配置

### 1. 加学习通账号

面板 → 学习通 → **扫码登录** 或 **账号密码登录**。

- **扫码**：面板出二维码，手机学习通 App 扫 → 确认 → 点「保存」加入学习者
- **账号密码**：直接填手机号 + 密码，后台自己提交

容器里没有显示器，所以「打开登录窗口」这条路不存在（代码里
`can_show_window()` 返回 False，会自动禁用）。

### 2. 加搜题酱账号（号池）

面板 → 号池 → 扫码。码出来后用**大学搜题酱 App** → 我的 → 电脑端扫码。

### 3. 扫课程目录

学习者 → 扫描。扫完能看到每门课的任务点进度。

### 4. 建任务

任务 → 新建 → 选学习者 + 课程 + 勾选项。

---

## 五、常见问题

### 容器起来但浏览器启动失败

```
playwright._impl._errors.Error: BrowserType.launch_persistent_context:
Executable doesn't exist at /ms-playwright/chromium-XXXX/...
```

**原因**：镜像里的 Chromium 版本和 `requirements.docker.txt` 里的
`playwright==1.65.2` 不匹配。

**修法**：确认 Dockerfile 第一行是 `FROM mcr.microsoft.com/playwright:v1.65.2-noble`
（版本号必须和 pip 装的 playwright 完全一致）。

### 日志里出现 "Tab crashed" / "Target closed"

**原因**：`/dev/shm` 太小。

**修法**：确认 compose 里有 `shm_size: 2gb`。`docker inspect brushctl | grep -i shm`
能看到实际值。

### 页面能开但视频不播

**原因**：autoplay 策略。

**修法**：`config.docker.yaml` 里必须有
`--autoplay-policy=no-user-gesture-required`（已在默认配置里）。

### 群晖上 `docker compose` 命令不存在

DSM 7.2 的 Container Manager 自带 compose，但命令名可能是：

```bash
sudo docker-compose up -d --build     # 老写法
```

或者直接用图形界面（步骤 B）。

### 内存一直涨

`docker stats brushctl` 看着。2 槽位稳定在 1.5~2.5 GB。持续超过 4 GB
说明有页面没释放 —— 重启容器，然后反馈日志。

### 想换扩展版本

compose 里把这一行的注释去掉：

```yaml
- ./src/patches/stj_ext_patched:/app/patches/stj_ext_patched:ro
```

然后把新的扩展目录放到 `./src/patches/stj_ext_patched`。

---

## 六、运维命令

```bash
# 看状态
sudo docker compose ps
sudo docker stats brushctl

# 看日志
sudo docker compose logs -f --tail=100

# 重启（改完 config 后）
sudo docker compose restart

# 代码更新后重建
sudo docker compose up -d --build

# 备份数据
sudo tar czf brushctl-backup-$(date +%Y%m%d).tar.gz \
    -C /volume1/docker brushctl-data

# 完全卸载（保留数据）
sudo docker compose down
```

---

## 七、数据在哪

| 内容 | 容器内路径 | 宿主机 |
|---|---|---|
| 数据库 | `/app/data/brushctl.sqlite3` | `volumes/data/`（或你配的绝对路径） |
| 题库 | `/app/data/quiz_bank.json` | 同上 |
| 字体表 | `/app/data/cxfont_table.json` | 同上 |
| 浏览器 profile | `/app/data/profiles/slot*/` | 同上（**可删，登录态在数据库里**） |
| 配置 | `/app/config.yaml` | `config.docker.yaml`（只读挂载） |

**profile 目录可以随时删** —— 登录态存在 `learner.cookies` 和 `dx_account.cookies`，
profile 只是浏览器缓存。删了下次启动重新加载 Cookie 即可。

---

## 八、安全提醒

服务监听 `0.0.0.0`，但 compose 默认只映射宿主机 `127.0.0.1:8787`。
如果改成对外映射或经反向代理暴露，务必在 `config.docker.yaml` 里设 `token`。

---

## 九、打开浏览器

学习者 → 打开浏览器，会在面板内弹出远程浏览器窗口。后端为一个学习者单独启动无界面 Chromium（独立 profile，载入库里的 Cookie 和当前搜题酱账号），把课程页面截图送到面板；点击、滑动、输入、回车、返回和「全部课程」都会转回浏览器执行。

- 默认直接打开新版「总课程」页（`mooc2-ans`），每门课的任务点进度一眼可见，不用再点「体验新版」。
- 只在打开时启动，点「关闭」就结束会话并关闭浏览器；长时间无操作会自动回收。
- 同一个学习者有排队或运行中的任务时默认拒绝打开，避免同一账号两处登录把刷课顶掉；确实要看可以点「强制打开」。
- 只在平台域名（学习通 / 搜题酱等）内浏览，点到外链会停在拦截页提示「请返回全部课程」。
- 同时只允许一个浏览会话；画面没变化时不会重复传输截图；不需要 Xvfb / x11vnc / noVNC，也不额外开端口。

---

## 十、全部打进镜像（开箱即用）

> 注：公开仓库默认**不带** `src/data.seed/brushctl.sqlite3`（种子数据库）和
> `src/data.seed/quiz_bank.json`（题库），见开头「仓库说明」。自行把它们放进
> `src/data.seed/` 后重新构建镜像，下面这条「开箱即用」的流程才成立；
> 不放种子也能启动，只是首次为空白数据。

镜像里已经带了**种子数据**，第一次启动就能直接用，不用额外准备：

| 内容 | 来源 | 会不会覆盖你的数据 |
|---|---|---|
| 数据库（账号 / 课程 / 任务历史） | `src/data.seed/brushctl.sqlite3` | **不会**（已存在就跳过） |
| 题库 | `src/data.seed/quiz_bank.json` | **不会** |
| 字体表 / 字库 | `src/data.seed/` | **不会** |
| 搜题酱扩展 | `src/patches/stj_ext_patched/` | 镜像内置，挂卷时以卷为准 |
| 默认配置 | `config.docker.yaml` | 挂卷时以挂载的为准 |

数据库那份是 **SQLite 一致性快照**（用在线备份 API 导出的），不是直接
`cp` 的 `.sqlite3` —— 后者会漏掉 WAL 里还没 checkpoint 的事务。

### 种子只铺一次

`entrypoint.sh` 里的判断是：

```sh
[ -f "$SEED_DIR/$f" ] && [ ! -f "$DATA_DIR/$f" ] && cp ...
```

也就是**目标文件不存在才复制**。所以：

- 第一次启动 → 铺种子
- 第二次启动 → 跳过（`log` 会打「跳过种子」）
- 你扫的题库、加的账号 → 一直都在

### 想重置成出厂状态

```bash
# 清空数据目录后重启，entrypoint 会重新铺一份
sudo docker compose down
sudo rm -rf ./volumes/data/*
sudo docker compose up -d
```

容器内不挂卷时（数据活在容器里）：

```bash
sudo docker compose down -v      # -v 会删掉匿名卷
sudo docker compose up -d
```

### 完全不挂卷也能跑

compose 里 `./volumes/data:/app/data` 这一行**可以删掉**。
数据会写在容器自己的文件系统里，`docker compose down` 之后就没了 ——
适合「试一下」但不适合长期用。

---

## 十一、导出成单文件，拷到别的机器

```bash
# 1. 构建
sudo docker compose build

# 2. 导出（约 2.6 GB）
sudo docker save brushctl:latest -o brushctl.tar

# 3. 拷到目标机器后导入
sudo docker load -i brushctl.tar

# 4. 起（不用再 build）
sudo docker run -d --name brushctl \
  -p 8787:8787 \
  --shm-size=2gb \
  --memory=5g \
  --restart unless-stopped \
  -v /volume1/docker/brushctl-data:/app/data \
  brushctl:latest
```

注意 `--shm-size=2gb` 别漏 —— 不加的话 Chromium 播放视频会崩。
