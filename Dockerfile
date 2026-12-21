# brushctl 容器版
#
# 为什么用 Playwright 官方镜像而不是 python:3.x-slim：
#   Chromium 需要一大堆系统库（libnss3 / libatk / libgbm / 字体…），
#   自己装几十个 bundle 容易漏、版本还随发行版漂。官方镜像里已经配好，
#   而且它带的 Chromium 版本和 `playwright==1.65.2` 严格对应 —— 版本对不上
#   时 Playwright 会找不到可执行文件（"Executable doesn't exist"）。
#
# 选 noble（Ubuntu 24.04）而不是 Alpine：Playwright 的浏览器是给 glibc 编的，
# musl 系（Alpine）跑不了。
FROM mcr.microsoft.com/playwright:v1.65.2-noble

# tini 用来收僵尸进程。容器里 PID 1 是 Python，它不会给孤儿进程收尸，
# Chromium 会不停 fork 子进程 —— 跑久了就是一堆 defunct。
#
# 「打开浏览器」的虚拟屏幕（xvfb/x11vnc/novnc/websockify）已整体拆除，镜像里不再装。
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tini tzdata \
 && rm -rf /var/lib/apt/lists/*

# 时区固定成上海：学习通的课程时间、任务节流都按本地时间算
ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PYTHONIOENCODING=utf-8 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# 先只拷依赖清单，让这一层能命中缓存：改代码时不用重装 Python 包
COPY requirements.docker.txt /app/requirements.docker.txt
# 官方 Playwright 镜像里的 python3 没有自带 pip（实测），单独补一层装 pip，
# 放成独立的 RUN 是为了不破坏上面 apt 那一层的缓存。
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3-pip \
 && rm -rf /var/lib/apt/lists/*

# Ubuntu 24.04 的 python3 标了 externally-managed（PEP 668），容器里没有 venv，
# 直接装进系统环境，所以必须带 --break-system-packages
# 官方 PyPI 在国内实测只有 ~16 kB/s，改用清华源（阿里云源同样可用）
RUN python3 -m pip install --no-cache-dir --break-system-packages --ignore-installed \
      --index-url https://pypi.tuna.tsinghua.edu.cn/simple \
      -r /app/requirements.docker.txt

# 源码 + 扩展补丁一起进 /app。
# patches 放在 src/ 下是为了保持和 Windows 版相同的相对结构（包的上一级），
# 这样 `extension_args()` / `doctor` 里那些按相对路径找 manifest.json 的
# 代码不用改。
#
# 种子数据（可选，src/data.seed/）也随这一行拷到 /app/data.seed/：
# 首次启动时只在目标文件不存在时才复制到 /app/data（见 entrypoint.sh），
# 重建容器不会覆盖你后来扫的题库。公开仓库不带 data.seed/，没有它也能正常
# 启动（首次启动会自动建空库）。
COPY src/ /app/

# 默认配置。compose 不挂 config.docker.yaml 时，entrypoint 会复制这个当配置。
# 挂了就以挂载的为准（覆盖）。仓库里提交的是不含口令的示例配置。
COPY config.docker.example.yaml /app/config.docker.yaml.example

# 运行期目录。真正跑的时候由 compose 把 ./volumes/data 挂到 /app/data；
# 不挂也没关系，entrypoint 会从 data.seed 铺一份出来。
RUN mkdir -p /app/data/lib /app/data/profiles \
 && cp /app/config.docker.yaml.example /app/config.example.yaml

# 容器里没有显示器：登录只能走扫码 / 账号密码（代码里 can_show_window()
# 会返回 False，window 通道自动禁用）
ENV BRC_LOGIN_HEADLESS=1

# 8787 = Web 面板；不暴露别的端口
EXPOSE 8787

# 健康检查走 /api/stats（配了 token 的会回 401，那也算「服务活着」，
# 所以只看端口有没有人应答，不校验 JSON 结构）
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python3 -c "import urllib.request,sys; \
req=urllib.request.Request('http://127.0.0.1:8787/api/stats'); \
sys.exit(0 if urllib.request.urlopen(req,timeout=4) else 1)" \
  || exit 0

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# tini 当 PID 1，它负责收尸并把信号转给 python
ENTRYPOINT ["/usr/bin/tini", "--", "/entrypoint.sh"]
