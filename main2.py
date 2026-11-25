#!/usr/bin/env python3
"""moocpy2 — 精简版英华学堂刷课工具入口。

用法：
    python main2.py                       # 读 账号密码.xlsx，全部账号开刷
    python main2.py -w 30                 # 30 个账号并行（账号内仍串行）
    python main2.py --whitelist 20260021001,20260021002
    python main2.py --dry-run             # 只列账号，不登录不刷课
"""

from __future__ import annotations

import argparse
import sys
import threading

from moocpy2 import __version__
from moocpy2.accounts import DEFAULT_ACCOUNTS_FILE, read_accounts
from moocpy2.client import StudyOptions
from moocpy2.runner import Console, Runner
from moocpy2.state import DEFAULT_STATE_FILE, ResumeState


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="moocpy2 — 精简版英华学堂刷课（账号内串行，账号间并行）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python main2.py --dry-run\n"
            "  python main2.py -w 30\n"
            "  python main2.py --whitelist 20260021001,20260021002\n"
        ),
    )
    parser.add_argument("--version", action="version", version=f"moocpy2 {__version__}")
    parser.add_argument(
        "-f", "--file", default=DEFAULT_ACCOUNTS_FILE,
        help=f"账号表路径（默认 {DEFAULT_ACCOUNTS_FILE}）",
    )
    parser.add_argument("-w", "--workers", type=int, default=0,
                        help="并行账号数（默认自动，账号内始终单线程）")
    parser.add_argument("--base-url", default="https://yit.xinghanjjkj.com",
                        help="站点地址")
    parser.add_argument("--school-id", type=int, default=0, help="学校 ID")
    parser.add_argument("--whitelist", default="",
                        help="优先刷课的学号，逗号分隔")
    parser.add_argument("--interval", type=float, default=10.0,
                        help="心跳间隔秒数（默认 10）")
    parser.add_argument("--step", type=int, default=10,
                        help="每次心跳的 studyTime 增量（默认 10）")
    parser.add_argument("--max-restarts", type=int, default=3,
                        help="单节点失败重试次数（默认 3）")
    parser.add_argument("--state", default=DEFAULT_STATE_FILE,
                        help=f"断点续传文件（默认 {DEFAULT_STATE_FILE}）")
    parser.add_argument("--no-resume", action="store_true", help="忽略断点续传记录")
    parser.add_argument("--dry-run", action="store_true", help="只列账号，不登录不刷课")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        accounts = read_accounts(args.file)
    except (FileNotFoundError, ValueError) as exc:
        print(f"读取账号失败: {exc}", file=sys.stderr)
        return 2

    print(f"账号 {len(accounts)} 个（来源: {args.file}）")
    whitelist = [name.strip() for name in args.whitelist.replace("，", ",").split(",") if name.strip()]

    state = ResumeState.load(args.state) if not args.no_resume else ResumeState(path=args.state)
    options = StudyOptions(
        base_url=args.base_url,
        school_id=args.school_id,
        heartbeat_interval=args.interval,
        heartbeat_step=args.step,
        max_restarts=args.max_restarts,
    )
    console = Console()
    runner = Runner(
        accounts=accounts,
        options=options,
        state=state,
        console=console,
        workers=args.workers,
        whitelist=whitelist,
        dry_run=args.dry_run,
    )

    stop = threading.Event()
    try:
        runner.run()
    except KeyboardInterrupt:
        stop.set()
        print("\n已中断", file=sys.stderr)
        return 130
    if runner.invalid:
        print(f"登录失败 {len(runner.invalid)} 个账号: "
              + ", ".join(a.username for a in runner.invalid[:20]), file=sys.stderr)
        if getattr(runner, "invalid_path", ""):
            print(f"  已保存到 {runner.invalid_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
