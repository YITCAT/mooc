"""命令行入口：run / account / stats 三个子命令。

面向个人、每平台一个账号、串行执行。新增平台只需在 platforms 里注册，
这里自动列出，无需改代码。
"""

from __future__ import annotations

import argparse
import getpass
import sys
import threading
from argparse import Namespace
from typing import List, Optional

from rich.console import Console as RichConsole

from . import __version__, platforms
from .config import (
    DATA_FILE, DISPLAY_NAME, DEFAULT_BASE_URL, DEFAULT_SCHOOL_ID, DEFAULT_INTERVAL, DEFAULT_STEP,
    DEFAULT_MAX_RESTARTS, DEFAULT_TIMEOUT, LOGIN_TIMEOUT, LOGIN_RETRIES, LOGIN_BACKOFF,
    setup_logging,
)
from .console import Console, banner, print_stats
from .engine import Engine
from .errors import ErrorCode, MoocError
from .models import Account
from .store import Store


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mooc",
        description="YITCAT 刷课助手 — 面向个人 · 多平台适配 · 串行执行",
    )
    parser.add_argument("-V", "--version", action="version", version=f"mooc {__version__}")
    sub = parser.add_subparsers(dest="command")

    # ---- run ----
    run = sub.add_parser("run", aliases=["刷课"], help="运行刷课（默认命令）")
    run.add_argument("-p", "--platform", default="yinghua",
                     help=f"平台标识（已注册: {', '.join(platforms.available())}）")
    run.add_argument("-d", "--dry-run", action="store_true", help="试运行，不登录不刷课")
    run.add_argument("-u", "--url", "--base-url", dest="base_url", default=None)
    run.add_argument("-s", "--school", "--school-id", dest="school_id", type=int, default=None)
    run.add_argument("-i", "--interval", type=float, default=None)
    run.add_argument("-t", "--step", type=int, default=None)
    run.add_argument("-r", "--restarts", "--max-restarts", dest="max_restarts", type=int, default=None)
    run.add_argument("--timeout", type=float, default=None)
    run.add_argument("--no-resume", action="store_true", help="忽略断点进度，全部重刷")
    run.add_argument("-S", "--state", default=DATA_FILE, help=f"数据文件（默认 {DATA_FILE}）")

    # ---- account ----
    acc = sub.add_parser("account", aliases=["账号"], help="管理每个平台的账号")
    acc.add_argument("action", choices=["add", "list", "remove"], nargs="?", default="list")
    acc.add_argument("-p", "--platform", help="平台标识")
    acc.add_argument("--username", help="学号/用户名")
    acc.add_argument("--password", help="密码（省略则交互式输入，不回显）")
    acc.add_argument("--name", default="", help="姓名（可选）")
    acc.add_argument("--base-url", "--url", dest="base_url", default=None, help="站点地址")
    acc.add_argument("--school-id", "-s", dest="school_id", type=int, default=None, help="学校 ID")
    acc.add_argument("-S", "--state", default=DATA_FILE)

    # ---- stats ----
    stat = sub.add_parser("stats", aliases=["统计"], help="查看运行统计")
    stat.add_argument("-p", "--platform", help="平台标识（默认全部）")
    stat.add_argument("-S", "--state", default=DATA_FILE)
    return parser


def _options_from_args(args) -> dict:
    """命令行覆盖 > 存储里的账号配置 > 默认值。"""
    return {
        "base_url": getattr(args, "base_url", None),
        "school_id": getattr(args, "school_id", None),
        "interval": getattr(args, "interval", None),
        "step": getattr(args, "step", None),
        "max_restarts": getattr(args, "max_restarts", None),
        "timeout": getattr(args, "timeout", None),
        "login_timeout": LOGIN_TIMEOUT,
        "login_retries": LOGIN_RETRIES,
        "login_backoff": LOGIN_BACKOFF,
    }


def _merge_options(stored: dict, cli: dict, platform: str) -> dict:
    """合并配置：CLI 显式值 > 存储 > 默认。"""
    defaults = {
        "base_url": DEFAULT_BASE_URL, "school_id": DEFAULT_SCHOOL_ID,
        "interval": DEFAULT_INTERVAL, "step": DEFAULT_STEP,
        "max_restarts": DEFAULT_MAX_RESTARTS, "timeout": DEFAULT_TIMEOUT,
    }
    result = dict(defaults)
    for key in ("base_url", "school_id", "interval", "step", "max_restarts", "timeout"):
        value = stored.get(key)
        if value is not None:
            result[key] = value
    for key, value in cli.items():
        if value is not None:
            result[key] = value
    return result


def _cmd_account(args, console: RichConsole) -> int:
    store = Store(args.state)
    action = args.action
    if action == "list":
        accounts = store.all_accounts()
        if not accounts:
            console.print("[yellow]还没有配置任何账号。用 account add 添加。[/]")
            return 0
        table = console.print
        from rich.table import Table
        t = Table(title="已配置账号", header_style="bold cyan")
        t.add_column("平台")
        t.add_column("账号")
        t.add_column("姓名")
        t.add_column("站点")
        for platform, info in sorted(accounts.items()):
            t.add_row(platform, str(info.get("username", "")),
                      str(info.get("name", "")), str(info.get("base_url", "")))
        console.print(t)
        return 0

    if not args.platform:
        console.print("[red]请指定 -p/--platform[/]")
        return 2

    if action == "add":
        if not args.username:
            console.print("[red]add 需要 --username[/]")
            return 2
        password = args.password
        if not password:
            try:
                password = getpass.getpass("密码（输入不回显）: ").strip()
            except (EOFError, KeyboardInterrupt):
                return 130
        if not password:
            console.print("[red]密码不能为空[/]")
            return 2
        account = Account(args.username, password, args.name)
        options = {}
        if getattr(args, "base_url", None):
            options["base_url"] = args.base_url
        if getattr(args, "school_id", None) is not None:
            options["school_id"] = args.school_id
        store.set_account(args.platform, account, options)
        console.print(f"[green]已保存 {args.platform} 账号 {args.username}[/]")
        return 0

    if action == "remove":
        if store.remove_account(args.platform):
            console.print(f"[green]已移除 {args.platform} 账号[/]")
        else:
            console.print(f"[yellow]{args.platform} 没有配置账号[/]")
        return 0
    return 2


def _cmd_stats(args, console: RichConsole) -> int:
    store = Store(args.state)
    counts = store.status_counts(args.platform)
    rows = store.results(args.platform)
    latest = store.latest_run(args.platform)
    print_stats(
        console, counts, rows,
        platform=args.platform or "",
        run_id=latest.id if latest else 0,
    )
    return 0


def _cmd_run(args, console: RichConsole) -> int:
    store = Store(args.state)
    if store._load_error:
        console.print(f"[yellow]警告: {store._load_error}[/]")
    platform = args.platform
    if platform not in platforms.available():
        console.print(
            f"[red]未知平台: {platform}[/]；已注册: {', '.join(platforms.available())}"
        )
        return 2

    saved = store.get_account(platform)
    if not saved:
        console.print(
            f"[red]{platform} 还没有配置账号。[/] 先运行：mooc account add -p {platform} "
            "--username 学号 --password 密码"
        )
        return 2

    account = Account(
        username=str(saved.get("username", "")),
        password=str(saved.get("password", "")),
        name=str(saved.get("name", "")),
    )
    if not account.username or not account.password:
        console.print("[red]账号配置不完整（缺 username/password）[/]")
        return 2

    options = _merge_options(saved, _options_from_args(args), platform)
    if getattr(args, "no_resume", False):
        store.clear_progress(platform)

    from .models import PlatformAdapter
    dummy = platforms.create(platform, account, options)
    display_name = getattr(dummy, "display_name", platform)
    dummy.close()
    banner(console, display_name, account.username or account.name,
           "试运行" if args.dry_run else "串行", args.state)

    ui = Console(console)
    engine = Engine(
        platform=platform, account=account, options=options, store=store,
        console=ui, dry_run=args.dry_run,
        stop_event=threading.Event(),
    )
    try:
        result = engine.run()
    except KeyboardInterrupt:
        ui.stop()
        console.print("[yellow]已中断[/]")
        return 130
    except MoocError as exc:
        ui.stop()
        console.print(f"[red]运行失败: {exc}[/]")
        return 1

    counts = store.status_counts(platform)
    stats_obj = result.get("stats") if result else None
    total = stats_obj.nodes if stats_obj else 0  # nodes 已是总数，其余是子集
    # 试运行不写库，直接用本次结果填充汇总，避免汇总空白
    if not counts and result:
        counts = {result.get("status", "unknown"): 1}
    ui.summary(counts, total, args.state,
               interrupted=engine.interrupted,
               elapsed=result.get("elapsed", 0.0) if result else 0.0)

    if result and result.get("status") == "bad-login":
        console.print(f"[red]登录失败：{result.get('message', '')}[/]")
        return 3
    if result and result.get("status") == "failed":
        return 1
    return 0


def _pause_at_end() -> None:
    """双击启动时结束前停一下，避免终端窗口一闪而过。"""
    try:
        input("\n按回车键退出...")
    except (EOFError, KeyboardInterrupt):
        pass


def _ask(prompt: str, default: str = "") -> str:
    """带默认值的交互式输入；EOF / Ctrl+C 向外抛出。"""
    suffix = f"[{default}]" if default else ""
    value = input(f"{prompt}{suffix}: ").strip()
    return value or default


def _pick_platform(console: RichConsole) -> str:
    available = platforms.available()
    if not available:
        return "yinghua"
    if len(available) == 1:
        return available[0]
    console.print("[bold cyan]请选择平台：[/]")
    for index, name in enumerate(available, 1):
        console.print(f"  {index}. {name}")
    choice = _ask("输入序号", "1")
    try:
        idx = int(choice) - 1
    except ValueError:
        idx = 0
    return available[idx] if 0 <= idx < len(available) else available[0]


def _setup_wizard(store: Store, platform: str, console: RichConsole) -> None:
    """首次双击：交互式引导填学号、姓名、密码，保存到数据文件。"""
    console.print(f"\n[bold cyan]首次使用 — 配置 {platform} 账号[/]")
    console.print("[dim]密码输入时不会显示在屏幕上。[/]\n")
    while True:
        username = _ask("学号 / 用户名")
        password = ""
        if username:
            try:
                password = getpass.getpass("密码: ").strip()
            except (EOFError, KeyboardInterrupt):
                password = ""
        name = _ask("姓名（可留空）")
        if username and password:
            break
        console.print("[red]账号和密码不能为空，请重新输入。[/]")
    store.set_account(platform, Account(username, password, name))
    console.print(f"[green]账号已保存（{username}）。[/]")


def _launcher_body(console: RichConsole) -> int:
    """双击启动的实际流程：有账号直接刷，没有就先向导配置。"""
    store = Store(DATA_FILE)
    platform = _pick_platform(console)
    saved = store.get_account(platform)
    if not saved:
        # 首次：引导填写账号并保存
        _setup_wizard(store, platform, console)
    else:
        console.print(f"[dim]使用已配置账号：{saved.get('username', '')}[/]")

    # 构造与 `mooc run` 等价的参数，复用同一套刷课逻辑
    args = Namespace(
        command="run", platform=platform, dry_run=False,
        base_url=None, school_id=None, interval=None, step=None,
        max_restarts=None, timeout=None, no_resume=False, state=DATA_FILE,
    )
    return _cmd_run(args, console)


def _launcher(console: RichConsole) -> int:
    """双击 exe（无命令行参数）时的入口。

    关键：整个流程包在 try/finally 里，无论成功、报错、EOF、Ctrl+C，
    结束前都暂停，保证窗口不会一闪而过。
    """
    console.print(f"[bold green]{DISPLAY_NAME} v{__version__}[/]")
    code = 2
    try:
        code = _launcher_body(console)
    except KeyboardInterrupt:
        console.print("\n[yellow]已中断[/]")
        code = 130
    except (EOFError, OSError, ValueError, MoocError) as exc:
        console.print(f"\n[red]运行失败: {exc}[/]")
        code = 1
    except Exception as exc:  # 双击启动时兜底：任何异常都不能让窗口闪退
        console.print(f"\n[red]出错了: {type(exc).__name__}: {exc}[/]")
        code = 1
    finally:
        _pause_at_end()
    return code


def main(argv: Optional[List[str]] = None) -> int:
    setup_logging()
    console = RichConsole()
    if argv is None:
        argv = sys.argv[1:]
    # 无任何参数（双击启动）：进交互式启动器
    if not argv:
        return _launcher(console)
    parser = build_parser()
    # 给了参数但没给子命令（如 `mooc -d`）时前置 run。
    # -V/--version 等特殊标志优先保留，不能被吞进 run 子命令。
    first = argv[0] if argv else ""
    if first in ("-V", "--version", "-h", "--help"):
        pass
    else:
        known_commands = set(parser._subparsers._group_actions[0].choices) if parser._subparsers else set()
        if first not in known_commands:
            # 兼容 `account add` / `account list` 这类把 action 写在前面的用法
            if first in ("account", "账号", "stats", "统计"):
                pass
            else:
                argv = ["run", *argv]
    args = parser.parse_args(argv)
    try:
        if args.command in ("account", "账号"):
            return _cmd_account(args, console)
        if args.command in ("stats", "统计"):
            return _cmd_stats(args, console)
        if args.command in ("run", "刷课"):
            return _cmd_run(args, console)
    except (OSError, ValueError) as exc:
        console.print(f"[red]错误: {exc}[/]")
        return 2
    return 2


__all__ = ["build_parser", "main"]
