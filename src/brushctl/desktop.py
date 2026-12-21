"""Start one local service and open its control panel in the default browser."""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from .config import _project_root, get_config

# 启动日志固定落在**项目根**的 data/ 下，不跟 cwd 走。
#
# 以前是 `Path('data/launcher.log')` —— 相对当前工作目录。从别处启动
# （计划任务、快捷方式、`cd C:\ && python -m brushctl`）时会写到
# `C:\Windows\data\launcher.log`：那个目录通常没写权限，`LOG.open('ab')`
# 直接抛 PermissionError，服务起不来，而用户看到的只是「启动失败」。
# 现在跟 `config._abs` 一样按项目根解析，换机器/换目录都不用改。
LOG = Path(_project_root()) / 'data' / 'launcher.log'
_http = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _request(path: str, *, method: str = 'GET'):
    cfg = get_config().server
    host = {'0.0.0.0': '127.0.0.1', '::': '::1'}.get(cfg.host, cfg.host)
    host = f'[{host}]' if ':' in host else host
    request = urllib.request.Request(f'http://{host}:{cfg.port}{path}', method=method)
    if cfg.token:
        request.add_header('X-Brush-Token', cfg.token.strip())
    return request


def _probe() -> str:
    """探一下端口上是不是我们的服务。返回 `ok` / `auth` / `down`。

    为什么不能只返回 bool：`server.token` 配了以后，`/api/stats` 对不带
    `X-Brush-Token` 的请求回 **401**。旧 `_already_running()` 把 401 当成
    「没起服务」，于是：

      * `stop_server()` 拒绝停一个明明在跑的服务；
      * `run_launcher()` 又去起一个，新进程 `SO_EXCLUSIVEADDRUSE` 抢不到端口，
        15 秒后弹 MessageBox「服务启动失败」—— 而服务其实一直在跑。

    真正的原因是「配置里的 token 与运行中那个进程读到的不一致」，得让用户
    看到这句话，而不是被误导去查端口。
    """
    try:
        with _http.open(_request('/api/stats'), timeout=1) as response:
            stats = json.load(response)
        return 'ok' if isinstance(stats, dict) and {'handlers', 'presets'} <= stats.keys() else 'down'
    except urllib.error.HTTPError as exc:
        return 'auth' if exc.code in (401, 403) else 'down'
    except (OSError, ValueError):
        return 'down'


def _already_running() -> bool:
    return _probe() == 'ok'


def run_server() -> int:
    import uvicorn

    _force_utf8_stdio()
    cfg = get_config().server
    family, kind, proto, _, address = socket.getaddrinfo(
        cfg.host, cfg.port, type=socket.SOCK_STREAM)[0]
    with socket.socket(family, kind, proto) as sock:
        if os.name == 'nt':
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(address)
        except OSError as exc:
            print(f'服务无法监听 {cfg.host}:{cfg.port}：{exc}', file=sys.stderr)
            return 1

        from .api.app import app, quiet_access_log

        quiet_access_log()
        server = uvicorn.Server(uvicorn.Config(app, host=cfg.host, port=cfg.port))
        app.state.request_shutdown = lambda: setattr(server, 'should_exit', True)
        try:
            server.run(sockets=[sock])
        except KeyboardInterrupt:
            pass
        finally:
            del app.state.request_shutdown
        return 0 if server.started else 1


def _force_utf8_stdio() -> None:
    """把 stdout/stderr 钉成 UTF-8。

    为什么必须有：服务端是用 `pythonw.exe` 起的（无控制台），此时 Python 的
    标准输出编码取的是**系统 ANSI 代码页**（中文 Windows 是 cp936）。日志里
    一旦出现「」（全角括号）、生僻字这类 GBK 编不出来的字符，就会写成一串
    `锛岃缃嶄釜` 这样的混码 —— 而且 `logging` 与 `print` 会各用各的编码，
    于是同一个文件里 UTF-8 和 GBK 段落混排，`tail` 出来一半是乱码。

    实测 `data/srv.out.log` 里 `[sched] scheduler Xin:… 启动，槽位 4` 与
    `[sched] scheduler Xin:… 鍚�鍔�锛屾Ы浣� 4` 交替出现，就是这个原因。

    改法是把两个流都 reconfigure 成 utf-8 + errors='replace'：编不出来的字符
    变成 `?`，至少不会污染整行，也不会因为 UnicodeEncodeError 把调用方打断。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            pass


def _spawn_flags() -> int:
    """Windows 上让服务进程**彻底脱离父进程**的 creationflags。

    踩过的坑（2026-12-09）：原来写的是

        creationflags=CREATE_NO_WINDOW
        start_new_session=os.name != 'nt'      # ← Windows 上是 False

    `start_new_session` 是 POSIX 的 setsid，Windows 分支被显式关掉，于是
    服务只拿了 `CREATE_NO_WINDOW`（0x08000000）。这个标志**不脱离进程组** ——
    父进程一退出，Windows 会顺着进程组把子进程一起收掉。现象就是
    「关掉启动它的那个程序，brushctl 就没了」。

    Windows 上正确的组合：
      * `DETACHED_PROCESS`(0x8)             没有控制台，也不收父进程控制事件
      * `CREATE_NEW_PROCESS_GROUP`(0x200)   自成进程组，不被父组信号波及
      * `CREATE_BREAKAWAY_FROM_JOB`(0x1000000)
          父进程若在 Job 对象里（很多宿主/IDE/终端都会建），子进程默认会被
          一起 kill。这个标志让它脱离 Job。父进程没建 Job 时传它会
          ERROR_ACCESS_DENIED，所以调用方要降级重试。
    """
    if os.name != 'nt':
        return 0            # POSIX 走 start_new_session=True
    return (subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_BREAKAWAY_FROM_JOB)


def _spawn_server(argv: list[str], log, env: dict[str, str]):
    """起服务进程；`CREATE_BREAKAWAY_FROM_JOB` 不被接受时逐级降级。"""
    attempts = [(_spawn_flags(), True)]
    if os.name == 'nt':
        attempts.append((subprocess.DETACHED_PROCESS
                         | subprocess.CREATE_NEW_PROCESS_GROUP, True))
        attempts.append((subprocess.CREATE_NO_WINDOW, False))
    last: Exception | None = None
    for flags, new_session in attempts:
        try:
            return subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=log,
                stderr=subprocess.STDOUT, creationflags=flags,
                start_new_session=new_session, env=env,
            )
        except OSError as exc:
            last = exc
            continue
    raise last if last is not None else RuntimeError("无法启动服务进程")


def _server_python() -> str:
    """Windows 上用 pythonw 起服务端，避免留下一个黑底控制台窗口。

    `python.exe` 是控制台程序，即便加了 CREATE_NO_WINDOW，从某些宿主（WMI、
    计划任务、别的 GUI 进程）拉起时仍可能带出一个只有标题的 console host 窗口。
    `pythonw.exe` 是没有控制台子系统的孪生解释器，配合重定向的 stdout 一样能写日志。
    """
    if os.name != 'nt':
        return sys.executable
    candidate = Path(sys.executable).with_name('pythonw.exe')
    return str(candidate) if candidate.exists() else sys.executable


def run_launcher(*, background: bool = False) -> int:
    url = _request('/ui/').full_url
    state = _probe()
    if state == 'auth':
        message = ('这个端口上已经有一个 brushctl 在跑，但它用的 token 与当前'
                   ' config.yaml 里的不一致。\n'
                   '要么把 config.yaml 的 server.token 改成它启动时用的那个，'
                   '要么先停掉它再启动。')
        print(message, file=sys.stderr)
        if os.name == 'nt' and not background:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, message, 'brushctl 启动提示', 0x30)
        return 0
    if state != 'ok':
        LOG.parent.mkdir(parents=True, exist_ok=True)
        # PYTHONUTF8 / PYTHONIOENCODING 必须显式给：`pythonw.exe` 没有控制台，
        # 子进程默认按 cp936 打开 stdout，日志里的中文会写成混码（见
        # `_force_utf8_stdio` 的说明）。这里给了之后，即使子进程里 reconfig
        # 没生效，日志文件也是干净的 UTF-8。
        env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'}
        with LOG.open('ab', buffering=0) as log:
            # 关键：必须让服务脱离父进程的进程组 / Job 对象。
            # 否则启动它的那个程序（终端、IDE、某个会话）一退出，
            # Windows 会顺着进程组把服务一起收掉 —— 现象就是
            # 「关掉启动器，brushctl 就没了」。
            process = _spawn_server(
                [_server_python(), '-u', '-m', 'brushctl', 'start', '--foreground'],
                log, env)
        # A concurrent launcher may have won the bind. Both can reuse its service.
        deadline = time.monotonic() + 15
        child_exited = False
        while time.monotonic() < deadline:
            if _already_running():
                break
            if not child_exited and process.poll() is not None:
                deadline = min(deadline, time.monotonic() + 2)
                child_exited = True
            time.sleep(0.2)
        else:
            message = f'服务启动失败或尚未就绪\n{url}\n启动日志：{LOG.resolve()}'
            print(message, file=sys.stderr)
            if os.name == 'nt' and not background:
                import ctypes
                ctypes.windll.user32.MessageBoxW(None, message, 'brushctl 启动提示', 0x10)
            return 1
    print(f'控制台：{url}')
    if not background:
        webbrowser.open(url)
    return 0


def _brushctl_pids() -> list[int]:
    """找出所有跑着 `python -m brushctl start` 的进程（不含自己）。

    为什么按进程扫，而不是只看端口：`run_launcher` 只保证「端口上有一个服务」，
    但**旧进程可以在端口被新进程抢走后继续活着** —— 它还握着浏览器和任务，
    继续按旧代码推进。2026-12-11 就是这么撞上的：

        PID 22760  12-10 21:15 启动   ← 旧代码，还活着，还在跑任务 147
        PID 16364  12-11 09:21 启动   ← 新代码，占着 8787

    结果任务 147 继续用旧判定把黄点节全跳过（done=44 = 18 绿勾 + 26 黄点），
    用户看到「7.x 根本没刷，直接跳到 9.2」。所以 stop 必须按进程清。
    """
    if os.name != 'nt':
        try:
            out = subprocess.run(['pgrep', '-f', r'-m brushctl start'],
                                 capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return []
        me = os.getpid()
        return [int(x) for x in out.split() if x.strip().isdigit() and int(x) != me]

    script = (
        "Get-CimInstance Win32_Process "
        "-Filter \"Name='pythonw.exe' OR Name='python.exe'\" | "
        "Where-Object { $_.CommandLine -like '*-m brushctl start*' } | "
        "ForEach-Object { $_.ProcessId }"
    )
    try:
        out = subprocess.run(['powershell', '-NoProfile', '-Command', script],
                             capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    me = os.getpid()
    pids: list[int] = []
    for line in out.splitlines():
        line = line.strip()
        if line.isdigit() and int(line) != me:
            pids.append(int(line))
    return pids


def _kill_pid(pid: int) -> bool:
    """强杀一个进程及其子进程树。"""
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'],
                           capture_output=True, timeout=20)
        else:
            os.kill(pid, signal.SIGKILL)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _port_listening() -> bool:
    """端口上还有没有人在 LISTENING。用来确认 stop 真的生效。

    不能用 `_probe()`：它要求 /api/stats 回业务 JSON，而服务正在收尾时那个
    请求也可能失败，会把「还在跑」误判成「已经停了」。
    """
    cfg = get_config().server
    host = {'0.0.0.0': '127.0.0.1', '::': '::1'}.get(cfg.host, cfg.host)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.4)
            return s.connect_ex((host, cfg.port)) == 0
    except OSError:
        return False


def stop_server() -> int:
    """停服务：先礼貌地发停止指令，再把**所有**残留进程清掉，最后确认端口释放。

    只发 `/api/shutdown` 是不够的 —— 它只停端口上那**一个**进程。被新进程抢走
    端口的旧进程会变成孤儿，继续跑旧代码（见 `_brushctl_pids` 的说明）。
    三步都要做：

      1. HTTP 停止指令：让占端口的那个正常收尾（关浏览器、落库、归还租约）
      2. 按进程扫一遍，把仍然活着的（孤儿 + 拒绝退出的）强杀
      3. 确认端口不在 LISTENING，否则报错而不是假装成功
    """
    state = _probe()
    if state == 'auth':
        print('端口上确实有服务，但当前 server.token 与它不一致，发不了停止指令。\n'
              '将直接按进程清理（会丢掉正在跑的任务）。', file=sys.stderr)
    elif state == 'ok':
        try:
            with _http.open(_request('/api/shutdown', method='POST'), timeout=5):
                print('已请求停止服务。')
        except OSError as exc:
            print(f'发送停止指令失败：{exc}（改为强制清理）', file=sys.stderr)
    else:
        print('当前配置的地址上没有运行中的 brushctl 服务，直接按进程清理。')

    # 等它自己收尾：正常 8~20 秒（要关浏览器、flush 事件、归还租约）
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if not _port_listening() and not _brushctl_pids():
            break
        time.sleep(0.4)

    left = _brushctl_pids()
    if left:
        print(f'仍有 {len(left)} 个 brushctl 进程没退：{left}，强制结束。')
        for pid in left:
            _kill_pid(pid)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _brushctl_pids():
            time.sleep(0.3)

    leftover = _brushctl_pids()
    listening = _port_listening()
    if leftover or listening:
        print(f'停止未彻底完成：进程 {leftover}，端口在监听={listening}',
              file=sys.stderr)
        return 1
    print('服务已完全停止（进程与端口都已清空）。')
    return 0
