"""命令行入口：start / stop / pool / learner / task / login / doctor。"""
from __future__ import annotations

import argparse
import json
import sys

from .config import get_config
from .db import db, j, now
from .pool.quota import pool


def cmd_start(args: argparse.Namespace) -> None:
    from .desktop import run_launcher, run_server
    raise SystemExit(run_server() if args.foreground else run_launcher(background=args.background))


def cmd_stop(_: argparse.Namespace) -> None:
    from .desktop import stop_server
    raise SystemExit(stop_server())


def cmd_init(_: argparse.Namespace) -> None:
    db()
    print("db ready:", get_config().db.path)


def cmd_pool(args: argparse.Namespace) -> None:
    if args.action == "add":
        aid = pool.add(args.label, args.cookie or "", args.uid, args.vip)
        print("added", aid)
    elif args.action == "list":
        for a in pool.list():
            print(f"#{a['id']:<3} {a['label']:<20} {a['status']:<8} "
                  f"today={a['daily_used']:<4} ok={a['ok_count']:<5} fail={a['fail_count']}")
    elif args.action == "reset":
        pool.set_status(args.id, "active", 0)
        db().exec("UPDATE dx_account SET daily_used=0, fail_count=0 WHERE id=?", (args.id,))
        print("reset", args.id)
    elif args.action == "del":
        pool.delete(args.id)
        print("deleted", args.id)
    elif args.action == "stats":
        print(json.dumps(pool.stats(), ensure_ascii=False, indent=2))


def cmd_learner(args: argparse.Namespace) -> None:
    if args.action == "add":
        cookies = [{"name": k.strip(), "value": v.strip()}
                   for k, v in (p.split("=", 1) for p in (args.cookie or "").split(";") if "=" in p)]
        try:
            extra = json.loads(args.extra or "{}")
        except ValueError as exc:
            raise SystemExit(f"--extra 不是合法 JSON：{exc}") from exc
        # UPSERT：同一个 label 再 add 一次是「更新 cookie」，不抛 UNIQUE 约束错误。
        cur = db().exec(
            """INSERT INTO learner(label,platform,cookies,extra,created_at) VALUES(?,?,?,?,?)
               ON CONFLICT(label) DO UPDATE SET
                 platform=excluded.platform, cookies=excluded.cookies, extra=excluded.extra""",
            (args.label, args.platform, j(cookies), j(extra), now()))
        print("added" if cur.lastrowid else "updated", args.label)
    elif args.action == "list":
        for r in db().rows("SELECT id,label,platform,status FROM learner ORDER BY id"):
            print(f"#{r['id']:<3} {r['label']:<20} {r['platform']:<12} {r['status']}")


def cmd_task(args: argparse.Namespace) -> None:
    if args.action == "add":
        raw = args.payload or "{}"
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise SystemExit(f"--payload 不是合法 JSON：{exc}") from exc
        if not isinstance(payload, dict):
            raise SystemExit("--payload 必须是 JSON 对象，例如 '{\"course_id\": 12}'")
        cur = db().exec(
            """INSERT INTO task(learner_id,kind,payload,state,priority,next_run_at,
               created_at,updated_at) VALUES(?,?,?,'queued',?,?,?,?)""",
            (args.learner, args.kind, j(payload), args.priority,
             now() + (args.delay or 0), now(), now()))
        print("added", cur.lastrowid)
    elif args.action == "list":
        for r in db().rows("SELECT id,learner_id,kind,state,attempts,last_error FROM task"
                           " ORDER BY id DESC LIMIT 50"):
            print(f"#{r['id']:<4} L{r['learner_id']:<3} {r['kind']:<14} {r['state']:<10} "
                  f"{r['attempts']} {(r['last_error'] or '')[:60]}")


def cmd_login(args: argparse.Namespace) -> None:
    """命令行版的登录抓取（无 GUI 时用），本质与面板里的按钮同一套逻辑。"""
    from .api.login import PLATFORMS, login_manager
    import time as _t

    if args.platform not in PLATFORMS:
        print(f"platform 必须是 {sorted(PLATFORMS)}", file=sys.stderr)
        raise SystemExit(2)
    label = args.label or f"{args.platform}_{int(_t.time()) % 10000}"
    s = login_manager.start(args.platform, label)
    sid = s["sid"]
    print(f"已打开登录窗口，session={sid}，登录完成后自动抓取（Ctrl+C 放弃）…")
    try:
        while True:
            st = login_manager.get(sid)
            print(f"\r[{st['status']}] {st['message']}  cookie={st['cookie_count']}   ",
                  end="", flush=True)
            if st["status"] == "captured":
                break
            if st["status"] in ("error", "closed"):
                print("\n没抓到，退出")
                raise SystemExit(3)
            _t.sleep(1.5)
    except KeyboardInterrupt:
        login_manager.close(sid)
        raise SystemExit(130) from None
    print()
    sess = login_manager.sessions[sid]
    target = args.target or PLATFORMS[args.platform]["target"]
    cookies = [{"name": c["name"], "value": c["value"]} for c in sess.cookies]
    if target == "pool":
        print("入库 id=", pool.add(label, cookies))
    else:
        cur = db().exec(
            "INSERT INTO learner(label,platform,cookies,extra,created_at) VALUES(?,?,?,?,?)",
            (label, args.platform, j(cookies), j({}), now()))
        print("学习者 id=", cur.lastrowid)
    login_manager.close(sid)


def cmd_sidebar(args: argparse.Namespace) -> None:
    """单独验证「点插件自己的按钮」这条链路（不需要任务队列）。"""
    import asyncio
    import json as _json
    from .farm import sidebar
    from .farm.browser import BrowserSlot

    async def run() -> None:
        slot = BrowserSlot(args.slot)
        await slot.start()
        try:
            print("extension:", slot.extension_id, "headless:", not args.headed)
            page = await slot.new_page(args.url)
            print("settings:", _json.dumps(await sidebar.seed_settings(slot), ensure_ascii=True)[:240])
            if not args.no_fake_login:
                print("fake_login:", _json.dumps(await sidebar.fake_login(slot, uname=args.label),
                                                ensure_ascii=True))
            hosts = await sidebar.wait_sidebar(page, 30_000)
            print("hosts:", len(hosts))
            tools = await sidebar.tool_names(page)
            print("tools:", _json.dumps(tools, ensure_ascii=True))
            if args.dump:
                for d in await sidebar.dump(page):
                    print("  text:", d["text"].encode("unicode_escape").decode()[:300])
            if args.tool:
                r = await sidebar.click_tool(page, args.tool)
                print("click:", _json.dumps(r, ensure_ascii=True))
                await page.wait_for_timeout(4000)
                print("state:", _json.dumps(await sidebar.read_state(page), ensure_ascii=True)[:400])
                print("storage:", _json.dumps(await sidebar.read_progress(slot), ensure_ascii=True)[:400])
            if args.keep:
                print("页面保留，Ctrl+C 结束")
                await asyncio.sleep(args.keep)
                return
            await page.close()
        finally:
            await slot.stop()

    asyncio.run(run())


def cmd_doctor(_: argparse.Namespace) -> None:
    cfg = get_config()
    print("extension_dir:", cfg.farm.extension_dir)
    from pathlib import Path
    m = Path(cfg.farm.extension_dir) / "manifest.json"
    print("manifest:", "OK" if m.exists() else "MISSING — 先跑 patches/patch_ext.py")
    if m.exists():
        man = json.loads(m.read_text(encoding="utf-8"))
        print("  version:", man.get("version"), "| 是否已打补丁:",
              "是" if "brcBridge" in json.dumps(man) else "疑似未打（无 brcBridge）")
    # `webview` 只在 Windows/macOS 桌面版有意义（GUI 外壳），容器版和纯
    # Linux 服务器上本来就不装它 —— 所以缺了不算问题，单独标一下可选。
    for mod in ("playwright", "fastapi", "httpx"):
        try:
            __import__(mod)
            print(f"{mod}: OK")
        except ImportError:
            print(f"{mod}: 未安装")
    try:
        __import__("webview")
        print("webview: OK（桌面 GUI 外壳可用）")
    except ImportError:
        print("webview: 未安装（容器/Linux 无桌面，不影响服务）")
    print("slots:", cfg.farm.slots, "| headless:", cfg.farm.headless)
    print("pool:", pool.stats())
    print("web ui:", (Path(__file__).parent / "web" / "index.html").exists())
    # 字体反混淆的两个数据文件：缺了不会让服务起不来，但章节测验会在
    # 「解码题干」这一步才炸，而且只留一句 FileNotFoundError。这里提前报。
    from .farm import cxdec
    for name, fn in (("typr lib", cxdec.lib_path), ("font table", cxdec.table_path)):
        try:
            p = fn()
            print(f"{name}: OK ({p.name}, {p.stat().st_size} B)")
        except Exception as exc:  # noqa: BLE001
            print(f"{name}: MISSING — {exc}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser("brushctl")
    sub = p.add_subparsers(dest="cmd", required=True)

    start = sub.add_parser("start", aliases=["gui"], help="启动服务并打开控制台")
    mode = start.add_mutually_exclusive_group()
    mode.add_argument("--background", action="store_true", help="后台运行，不打开控制台")
    mode.add_argument("--foreground", action="store_true", help="在当前终端运行服务")
    start.set_defaults(fn=cmd_start)
    sub.add_parser("serve", help="兼容旧命令，等同 start --foreground").set_defaults(
        fn=cmd_start, foreground=True, background=False)
    sub.add_parser("stop", help="停止当前配置地址上的服务").set_defaults(fn=cmd_stop)
    sub.add_parser("init").set_defaults(fn=cmd_init)
    sub.add_parser("doctor").set_defaults(fn=cmd_doctor)

    pp = sub.add_parser("pool")
    pp.add_argument("action", choices=["add", "list", "reset", "del", "stats"])
    pp.add_argument("--label", default="")
    pp.add_argument("--cookie", default="")
    pp.add_argument("--uid")
    pp.add_argument("--vip", action="store_true")
    pp.add_argument("--id", type=int, default=0)
    pp.set_defaults(fn=cmd_pool)

    pl = sub.add_parser("learner")
    pl.add_argument("action", choices=["add", "list"])
    pl.add_argument("--label", default="")
    pl.add_argument("--platform", default="chaoxing")
    pl.add_argument("--cookie", default="")
    pl.add_argument("--extra", default="{}")
    pl.set_defaults(fn=cmd_learner)

    pt = sub.add_parser("task")
    pt.add_argument("action", choices=["add", "list"])
    pt.add_argument("--learner", type=int, default=0)
    pt.add_argument("--kind", default="brush_course")
    pt.add_argument("--payload", default="{}")
    pt.add_argument("--priority", type=int, default=100)
    pt.add_argument("--delay", type=int, default=0)
    pt.set_defaults(fn=cmd_task)

    plg = sub.add_parser("login", help="开窗口登录一次并把 Cookie 收进号池/学习者")
    plg.add_argument("platform", choices=["dx", "chaoxing", "zhihuishu", "welearn", "ouchn"])
    plg.add_argument("--label", default="")
    plg.add_argument("--target", choices=["pool", "learner"])
    plg.set_defaults(fn=cmd_login)

    ps = sub.add_parser("sidebar", help="验证「点插件自己的视频助手/解题助手」链路")
    ps.add_argument("--url", required=True)
    ps.add_argument("--tool", default="视频助手")
    ps.add_argument("--label", default="brushctl")
    ps.add_argument("--slot", type=int, default=97)
    ps.add_argument("--headed", action="store_true", help="开有窗口的浏览器（默认无头）")
    ps.add_argument("--no-fake-login", action="store_true")
    ps.add_argument("--dump", action="store_true")
    ps.add_argument("--keep", type=int, default=0, help="秒数，保留页面便于观察")
    ps.set_defaults(fn=cmd_sidebar)

    args = p.parse_args(argv)
    args.fn(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())