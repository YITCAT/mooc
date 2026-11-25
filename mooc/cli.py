"""命令行入口 + rich 终端显示（每账号一行，原地刷新）。"""

from __future__ import annotations

import argparse
import os
import re
import sys
import threading
import time
from typing import Dict, List, Optional, Union

from rich import box
from rich.console import Console as RichConsole
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__
from .app import (
    DEFAULT_ACCOUNTS_FILE,
    DEFAULT_STATE_FILE,
    AccountLine,
    ResumeState,
    Runner,
    read_accounts,
)
from .core import StudyOptions


STATUS_STYLE = {
    "等待": "dim",
    "刷课中": "bold cyan",
    "完成": "bold green",
    "跳过": "yellow",
    "失败": "bold red",
    "密码错": "red",
}
# 全部使用 ASCII，保证 GBK 终端也能输出（rich 的 Windows 渲染器
# 只对制表符做转换，✔/⊘/✖ 等符号在 GBK 下会 UnicodeEncodeError）
STATUS_ICON = {
    "等待": "[.]",
    "刷课中": "[>]",
    "完成": "[v]",
    "跳过": "[-]",
    "失败": "[x]",
    "密码错": "[!]",
}
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")


def _coerce(data: Union[str, AccountLine, Dict[str, str]]) -> AccountLine:
    if isinstance(data, AccountLine):
        return data
    if isinstance(data, dict):
        return AccountLine(
            username=str(data.get("username", "")),
            name=str(data.get("name", "")),
            status=str(data.get("status", "")),
            detail=str(data.get("detail", "")),
        )
    # 兼容旧的定宽字符串 "学号    姓名    状态  详情"
    parts = str(data).split(None, 3)
    parts += [""] * (4 - len(parts))
    return AccountLine(parts[0], parts[1], parts[2], parts[3])


class Console:
    def __init__(self, stream=None, refresh_per_second: float = 4.0) -> None:
        self._rich = RichConsole(file=stream or sys.stdout, highlight=False)
        self._tty = bool(self._rich.is_terminal)
        self._lock = threading.RLock()
        self._order: List[str] = []
        # 只保存正在并行运行的账号；完成/失败/跳过的一律移出表格。
        self._rows: Dict[str, AccountLine] = {}
        self._live: Optional[Live] = None
        self._refresh_per_second = refresh_per_second
        self._last_render = 0.0  # 非 TTY 下节流，避免每个节点都刷一行

    # ---------- 渲染 ----------
    @staticmethod
    def _status_text(status: str) -> Text:
        icon = STATUS_ICON.get(status, "·")
        return Text(f"{icon} {status}", style=STATUS_STYLE.get(status, ""))

    def _line(self, row: AccountLine) -> Text:
        line = Text()
        line.append(f"{row.username:<14}", style="bold")
        line.append(f"{(row.name or row.username):<10}  ")
        line.append_text(self._status_text(row.status))
        line.append(f"  {row.detail}", style="dim" if row.status == "刷课中" else "")
        return line

    def _table(self) -> Table:
        table = Table(
            show_header=True, header_style="bold magenta", expand=True,
            pad_edge=False, box=box.ASCII,
        )
        table.add_column("学号", style="bold", no_wrap=True)
        table.add_column("姓名", no_wrap=True, max_width=10)
        table.add_column("状态", no_wrap=True, justify="center")
        table.add_column("进度", no_wrap=True, width=22)
        table.add_column("详情", ratio=1, overflow="ellipsis")
        for key in self._order:
            row = self._rows.get(key)
            if row is None:
                continue
            match = _PCT_RE.search(row.detail)
            bar = ""
            if match:
                pct = float(match.group(1))
                filled = int(pct / 5)  # 20 格文本进度条，全 ASCII
                bar = f"[{'#' * filled}{'.' * (20 - filled)}] {pct:>5.1f}%"
            table.add_row(
                row.username,
                row.name or row.username,
                self._status_text(row.status),
                bar,
                row.detail,
            )
        return table

    def _ensure_live(self) -> None:
        if self._tty and self._live is None:
            self._live = Live(
                self._table(),
                console=self._rich,
                refresh_per_second=self._refresh_per_second,
                transient=False,
                vertical_overflow="visible",
            )
            self._live.start()

    def _put(self, key: str, data) -> AccountLine:
        row = _coerce(data)
        if key not in self._rows:
            self._order.append(key)
        self._rows[key] = row
        return row

    # ---------- 对外接口（runner 调用） ----------
    # 设计：终端只显示「当前正在并行运行」的账号；完成/失败/跳过的一律从
    # 表格移除，不再永久打印。逐个账号的明细写入结果文件，屏幕只在结束时
    # 输出一行总数汇总。这样屏幕上永远只有 <= workers 个学生。
    def start(self, key: str, data) -> None:
        with self._lock:
            self._put(key, data)
            self._ensure_live()
            if self._live is not None:
                self._live.update(self._table())

    def update(self, key: str, data) -> None:
        with self._lock:
            if key not in self._rows:
                return  # 不在活动列表里的账号不显示（已完成/未开始）
            self._put(key, data)
            if self._live is not None:
                now = time.monotonic()
                # 节流：避免每个节点心跳都重绘整张表，减轻开销
                if now - self._last_render >= 1.0 / self._refresh_per_second:
                    self._last_render = now
                    self._live.update(self._table())

    def finish(self, key: str, data) -> None:
        """账号结束：从活动表移除；明细交给结果文件，不在屏幕打印。"""
        with self._lock:
            self._rows.pop(key, None)
            if key in self._order:
                self._order.remove(key)
            if self._live is not None:
                self._live.update(self._table())

    def notice(self, text: str) -> None:
        """在活动表格上方打印一行提示（Live 激活时 rich 会自动让位）。"""
        with self._lock:
            self._rich.print(Text(text, style="bold yellow"))

    def summary(self, text: str) -> None:
        with self._lock:
            if self._live is not None:
                self._live.stop()
                self._live = None
            if self._tty:
                self._rich.print(Panel(Text(text, justify="center"), title="汇总", border_style="cyan"))
            else:
                self._rich.print(text)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="mooc — 精简版英华学堂刷课（账号内串行，账号间并行）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "常用示例（短选项为主）:\n"
            "  -w 30                       30 个账号并行\n"
            "  -l 20260021001,20260021002  优先刷指定学号\n"
            "  -d                          只列账号，不登录不刷课\n"
            "  -f 名单.csv -w 10           换账号表并指定并行数\n"
            "\n"
            "所有长选项与旧写法均可用，例如 --workers 等价于 -w，\n"
            "也可以用中文别名：--账号表 / --并行 / --白名单 / --试运行。\n"
        ),
    )

    # 短选项为主：短参数写在前面，长参数与中文别名作为兼容。
    parser.add_argument(
        "-V", "--version", action="version", version=f"mooc {__version__}",
        help="显示版本号并退出",
    )
    parser.add_argument(
        "-f", "--file", "--账号表", dest="file", metavar="路径",
        default=DEFAULT_ACCOUNTS_FILE,
        help=f"账号表路径（默认 %(default)s）",
    )
    parser.add_argument(
        "-w", "--workers", "--并行", dest="workers", metavar="N", type=int,
        default=0, help="并行账号数（默认自动，最多 20；账号内始终单线程）",
    )
    parser.add_argument(
        "-l", "--whitelist", "--白名单", dest="whitelist", metavar="学号,学号",
        default="", help="优先刷课的学号，逗号或中文逗号分隔",
    )
    parser.add_argument(
        "-u", "--url", "--base-url", "--站点", dest="base_url", metavar="地址",
        default="https://yit.xinghanjjkj.com", help="站点地址",
    )
    parser.add_argument(
        "-s", "--school", "--school-id", "--学校", dest="school_id", metavar="ID",
        type=int, default=0, help="学校 ID（默认 %(default)s）",
    )
    parser.add_argument(
        "-i", "--interval", "--间隔", dest="interval", metavar="秒",
        type=float, default=10.0, help="心跳间隔秒数（默认 %(default)s）",
    )
    parser.add_argument(
        "-t", "--step", "--步长", dest="step", metavar="N",
        type=int, default=10, help="每次心跳的 studyTime 增量（默认 %(default)s）",
    )
    parser.add_argument(
        "-r", "--restarts", "--max-restarts", "--重试", dest="max_restarts",
        metavar="N", type=int, default=3,
        help="单节点失败重试次数（默认 %(default)s）",
    )
    parser.add_argument(
        "-S", "--state", "--状态", dest="state", metavar="路径",
        default=DEFAULT_STATE_FILE, help="断点续传文件（默认 %(default)s）",
    )
    parser.add_argument(
        "-n", "--no-resume", "--重刷", dest="no_resume", action="store_true",
        help="忽略断点续传记录，全部重刷",
    )
    parser.add_argument(
        "-d", "--dry-run", "--试运行", dest="dry_run", action="store_true",
        help="只列账号，不登录不刷课",
    )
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
    stop = threading.Event()
    runner = Runner(
        accounts=accounts,
        options=options,
        state=state,
        console=console,
        workers=args.workers,
        whitelist=whitelist,
        dry_run=args.dry_run,
        stop_event=stop,
    )

    try:
        runner.run()
    except KeyboardInterrupt:
        # 兜底：runner.run() 内部已处理中断，这里仅防御极早期（如读表阶段）的中断。
        stop.set()
        console.notice("已中断")
        return 130
    if runner.invalid:
        print(f"登录失败 {len(runner.invalid)} 个账号: "
              + ", ".join(a.username for a in runner.invalid[:20]), file=sys.stderr)
        if getattr(runner, "invalid_path", ""):
            print(f"  已保存到 {runner.invalid_path}", file=sys.stderr)
    return 0


__all__ = ["Console", "AccountLine", "build_parser", "main"]
