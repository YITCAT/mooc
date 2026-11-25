"""启动流程 —— 原 Go 版 `bootstrap/` 包的等价实现。

`Run()` 的顺序与原版一致：
    InitLog() → Copyright() → InitConfig() → 启动 Web 面板 → 收集任务 → 执行任务

与原版的差异：
* 配置错误直接给出中文提示并返回非 0 退出码，而不是 `logrus.Fatal` 静默退出。
* Web 面板在后台线程里跑，主线程负责刷课；Ctrl+C 可以优雅停止。
* 没有任务时不会像原版那样零 worker 挂死。
"""

from __future__ import annotations

import argparse
import logging
import platform
import signal
import sys
import threading
import time
from dataclasses import replace
from typing import Optional, Sequence

from . import __version__
from .config import Config, ConfigError, User, dump_config, load_config, prune_users
from .dashboard import Dashboard
from .logger import Logger, configure, get_logger
from .task import Runner, Task, TaskSummary
from .web import WebServer
from .yinghua import StudyOptions

BANNER = r"""
 __   __  ___  _____   ____     _     _____
 \ \ / / |_ _||_   _| / ___|   / \   |_   _|
  \ V /   | |   | |  | |      / _ \    | |
   | |    | |   | |  | |___  / ___ \   | |
   |_|   |___|  |_|   \____|/_/   \_\  |_|
"""


def copyright_text() -> str:
    return (
        f"{BANNER}"
        f"Github: https://github.com/sheephearttidy/mooc\n"
        f"Version: v{__version__} Runtime: {platform.system()}/{platform.machine()} "
        f"Python Version: {platform.python_version()} Author: Jay\n"
    )


def print_copyright() -> None:
    print(copyright_text())


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="moocpy",
        description="英华学堂网课助手（Python 重构版）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "常用示例:\n"
            "  python -m moocpy                          # 按 config.json 中的设置刷课\n"
            "  python -m moocpy --dry-run                # 只登录并列出待刷课程，不实际刷课\n"
            "  python -m moocpy -t 10                    # 临时覆盖账号并发数\n"
            "  python -m moocpy -v                       # 在终端显示详细日志\n"
            "  python -m moocpy --no-web                 # 不启动 Web 日志面板\n"
            "\n配置:\n"
            "  账号、并发数、是否剔除错误账号、白名单都在 config.json 的 global 中设置；\n"
            "  日常直接运行 python -m moocpy 即可，终端按账号显示进度和实时日志。\n"
        ),
    )
    parser.add_argument(
        "-c", "--config", default="config.json", help="配置文件路径（默认 config.json）"
    )
    parser.add_argument(
        "--prune-invalid",
        "--remove-invalid",
        dest="prune_invalid",
        action="store_true",
        default=None,
        help="自动从配置文件中剔除账号或密码错误的账号（默认读取配置中的 global.prune_invalid）",
    )
    parser.add_argument(
        "-t",
        "--threads",
        "--account-limit",
        "--max-accounts",
        dest="account_limit",
        type=int,
        default=None,
        metavar="N",
        help="同时刷课的账号数上限（默认读取配置中的 global.threads；0 表示不限制）",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="在终端显示详细日志（默认只显示警告，进度由账号面板展示）",
    )
    parser.add_argument(
        "--no-web", action="store_true", help="不启动 Web 日志面板"
    )
    parser.add_argument(
        "--no-copyright", action="store_true", help="不打印启动横幅"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只登录并列出待刷课程，不实际刷课",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=10.0,
        help="心跳与进度轮询间隔秒数（默认 10）",
    )
    parser.add_argument(
        "--max-restarts",
        type=int,
        default=3,
        help="单节点进度轮询失败后的最大重开次数（默认 3）",
    )
    parser.add_argument(
        "--log-dir", default="logs", help="日志目录（默认 logs）"
    )
    parser.add_argument(
        "--version", action="version", version=f"moocpy {__version__}"
    )
    return parser.parse_args(argv)


def init_log(log_dir: str = "logs", console_level: int = logging.INFO) -> Logger:
    return configure(log_dir=log_dir, console_level=console_level)


def _batches(users: Sequence[object], size: int):
    """把账号切成批次；size <= 0 表示不限。"""
    if size <= 0:
        yield users
        return
    for start in range(0, len(users), size):
        yield users[start : start + size]


def prioritize_users(users: Sequence[User], whitelist: set[str]) -> tuple[User, ...]:
    """白名单账号排在最前面，其余保持原配置顺序。"""
    if not whitelist:
        return tuple(users)
    first = [user for user in users if user.username in whitelist]
    rest = [user for user in users if user.username not in whitelist]
    return tuple(first + rest)


def run(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)

    if not args.no_copyright:
        print_copyright()

    # 终端是 TTY 时用实时面板承载进度；先正常显示启动信息，进入刷课后只保留警告
    show_progress = sys.stdout.isatty()
    log = init_log(args.log_dir)

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        log.error("%s", exc)
        return 1

    # 命令行参数只做临时覆盖，默认全部从 config.json 的 global 读取
    threads = config.threads if args.account_limit is None else args.account_limit
    if threads < 0:
        log.error("--threads/--account-limit 必须 >= 0")
        return 2
    prune_invalid = (
        config.prune_invalid if args.prune_invalid is None else args.prune_invalid
    )
    if prune_invalid:
        log.info(
            "已启用自动剔除：账号或密码错误的账号会从 %s 中移除", args.config
        )

    # 白名单只认 config.json 的 global.whitelist：有谁就优先刷谁
    whitelist = set(config.whitelist)
    users = prioritize_users(config.users, whitelist)
    if whitelist:
        hit = {user.username for user in users if user.username in whitelist}
        log.info("配置白名单命中 %d 个账号，将优先刷课", len(hit))

    if threads and threads < len(users):
        total_batches = (len(users) + threads - 1) // threads
        log.info(
            "账号分批处理：每批最多 %d 个，共 %d 批",
            threads,
            total_batches,
        )

    stop_event = threading.Event()
    options = StudyOptions(
        heartbeat_interval=args.interval,
        poll_interval=args.interval,
        max_restarts=args.max_restarts,
        stop_event=stop_event,
    )

    web: Optional[WebServer] = None
    if not args.dry_run and not args.no_web:
        web = WebServer(config.host, config.port, logger=log)
        try:
            web.start()
        except OSError as exc:
            log.error("Web 面板启动失败（端口 %s 可能被占用）: %s", config.port, exc)
            web = None

    def handle_signal(signum: int, _frame: object) -> None:
        log.warning("收到信号 %s，正在停止...", signum)
        stop_event.set()

    previous = {}
    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
        if sig is None:
            continue
        try:
            previous[sig] = signal.signal(sig, handle_signal)
        except (ValueError, OSError):  # 非主线程无法设置信号处理器
            pass

    # 每个并发账号占两行：一行进度，一行最新日志
    dashboard: Optional[Dashboard] = None
    if show_progress and not args.dry_run:
        slots = threads if threads else config.limit
        dashboard = Dashboard(max_slots=max(1, slots), stream=sys.stdout, enabled=True)
        log.add_listener(dashboard.handle_log)

    # 记录真正开始执行的任务：已结课/已完成的任务不会走 on_task_start，
    # 收尾时也不该减少账号的并发计数。
    started_tasks: set[int] = set()
    started_lock = threading.Lock()

    def task_started(task: Task) -> None:
        if dashboard is None:
            return
        with started_lock:
            started_tasks.add(id(task))
        dashboard.start_task(
            task.user.username, task.course.name, task.course.progress * 100
        )

    def task_finished(task: Task) -> None:
        if dashboard is None:
            return
        with started_lock:
            started = id(task) in started_tasks
            started_tasks.discard(id(task))
        if started:
            dashboard.finish_task(task.user.username, task.status, task.message)

    # 启动信息已经打印完，刷课阶段把终端 INFO 日志静音，避免冲掉面板
    if show_progress and not args.verbose and dashboard is not None:
        log.set_console_level(logging.WARNING)

    summary = TaskSummary()
    invalid_users: list[User] = []

    def prune_detected() -> None:
        """把已确认账号/密码错误的账号从配置中剔除。

        每批结束都会调用，避免上千个账号要跑很久、或中途 Ctrl+C 时
        剔除结果丢失。只有 `--prune-invalid` 开启时才真正写回配置。
        """
        nonlocal config
        if not invalid_users or not prune_invalid:
            return
        updated, removed = prune_users(config, invalid_users)
        if not updated.users:
            log.warning(
                "所有账号都登录失败（账号或密码错误），为避免写出空配置，未修改 %s",
                args.config,
            )
            invalid_users.clear()
            return
        if removed:
            try:
                dump_config(updated, args.config)
            except OSError as exc:
                # 写回失败时保留名单，下一批 / 收尾再重试
                log.error("剔除账号后写回配置失败: %s", exc)
                return
            config = updated
            log.info("已从 %s 中剔除 %d 个账号或密码错误的账号", args.config, removed)
        invalid_users.clear()

    try:
        for batch in _batches(users, threads):
            if stop_event.is_set():
                break

            batch_config = replace(config, users=tuple(batch))
            runner = Runner(
                batch_config,
                options=options,
                logger=log,
                # 设置 threads 时启用账号级并行：N 个账号同时刷，每个账号最多 limit 门课
                account_parallel=len(batch) if threads else 0,
                on_task_start=task_started,
                on_task_done=task_finished,
            )

            # 每一批只登录、只刷这批账号，刷完再进入下一批
            tasks = runner.collect()
            invalid_users.extend(runner.invalid_users)
            prune_detected()
            if not tasks:
                log.warning("没有找到需要学习的课程")
                if dashboard is not None:
                    dashboard.clear()
                continue

            if args.dry_run:
                log.info("--dry-run 模式，以下 %s 门课程将被刷：", len(tasks))
                for task in tasks:
                    state = "已结课" if task.course.closed else (
                        "已完成" if task.course.finished else f"进度 {task.course.progress:.0%}"
                    )
                    log.info("  %s -> %s", task.label, state)
                continue

            part = runner.run(tasks)
            summary.total += part.total
            summary.done += part.done
            summary.skipped += part.skipped
            summary.failed += part.failed
            summary.cancelled += part.cancelled

            # 一批结束后清空面板，下一批重新显示当前并发的账号
            if dashboard is not None:
                dashboard.clear()
    except KeyboardInterrupt:
        log.warning("已中断")
    finally:
        for sig, handler in previous.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        if web is not None:
            web.stop()
        if dashboard is not None:
            log.remove_listener(dashboard.handle_log)
            dashboard.clear()
            dashboard.close()
        # 收尾信息重新走终端，让用户看到最终统计
        log.set_console_level(logging.INFO)

    log.info("%s", summary.as_line())

    if invalid_users:
        if prune_invalid:
            prune_detected()
        else:
            log.warning(
                "发现 %d 个账号或密码错误，可加 --prune-invalid 自动从配置中剔除",
                len(invalid_users),
            )

    if args.dry_run:
        return 0
    return 0 if summary.ok else 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        return run(argv)
    except KeyboardInterrupt:
        print("\n已取消", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
