"""命令行入口 + 终端显示（ANSI 光标控制，每账号一条，原地刷新不堆叠）。"""

from __future__ import annotations

import argparse
import os
import re
import sys
import threading
import time
from typing import Dict, List, Optional, Union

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


# ANSI 颜色码（仅色彩，不含光标控制；不依赖任何第三方终端库）。
# 全部使用 ASCII 图标，保证 GBK 终端也不会 UnicodeEncodeError。
_COLOR = {
    "等待": "\033[2m",       # 暗
    "刷课中": "\033[96m",    # 亮青
    "完成": "\033[92m",      # 亮绿
    "跳过": "\033[93m",      # 亮黄
    "失败": "\033[91m",      # 亮红
    "密码错": "\033[91m",
}
_RESET = "\033[0m"
STATUS_ICON = {
    "等待": "[.]",
    "刷课中": "[>]",
    "完成": "[v]",
    "跳过": "[-]",
    "失败": "[x]",
    "密码错": "[!]",
}
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")

# ANSI 光标控制：\\\\033[H 回左上；\\\\033[K 清到行尾；\\\\033[{n}A 上移 n 行
_CUP = "\033[H"
_EL = "\033[K"
_UP = "\033[{}A"
_HIDE_CURSOR = "\033[?25l"
_SHOW_CURSOR = "\033[?25h"


def _progress_bar(detail: str) -> str:
    """从详情里提取百分比，生成全 ASCII 文本进度条（GBK 终端安全）。"""
    match = _PCT_RE.search(detail)
    if not match:
        return ""
    pct = float(match.group(1))
    filled = max(0, min(20, int(pct / 5)))
    return f"[{'#' * filled}{'.' * (20 - filled)}] {pct:>5.1f}%"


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
    """用 ANSI 转义自己控制光标，实现「每账号一行、原地刷新、绝不堆叠」。

    不再依赖 rich Live（它在部分 VS Code 终端下无法正确把光标移回原行，
    导致每次刷新另起一行）。原理：每次重绘先把光标上移到活动区首行，
    逐行 \033[K 清行后重写；行数变化时清掉多余的行。
    """

    def __init__(self, stream=None, refresh_per_second: float = 4.0) -> None:
        self._stream = stream or sys.stdout
        self._tty = getattr(self._stream, "isatty", lambda: False)()
        self._lock = threading.RLock()
        self._order: List[str] = []
        self._rows: Dict[str, AccountLine] = {}
        self._printed = 0  # 当前屏幕上活动区占用的行数
        self._cursor_hidden = False
        self._refresh_per_second = refresh_per_second
        self._last_render = 0.0

    # ---------- 基础输出 ----------
    def _write(self, text: str) -> None:
        self._stream.write(text)
        self._stream.flush()

    @staticmethod
    def _width() -> int:
        try:
            import shutil
            return shutil.get_terminal_size((100, 24)).columns
        except Exception:
            return 100

    def _line(self, row: AccountLine) -> str:
        """一个账号 = 一行：图标 状态 学号 姓名 进度条 详情（带 ANSI 颜色）。"""
        icon = STATUS_ICON.get(row.status, ".")
        color = _COLOR.get(row.status, "")
        head = f"{icon} {row.status}"
        text = f"{color}{head}{_RESET} {row.username:<13}{(row.name or row.username):<9} "
        bar = _progress_bar(row.detail)
        if bar:
            text += f"\033[94m{bar}{_RESET} "
        text += row.detail
        # 截断到终端宽度：超长会自动换行，破坏行数计算
        width = self._width()
        if width > 20 and len(text) > width:
            text = text[: width - 1]
        return text

    def _redraw(self, force: bool = False) -> None:
        if not self._tty:
            return
        now = time.monotonic()
        if not force and now - self._last_render < 1.0 / self._refresh_per_second:
            return
        self._last_render = now
        lines = [self._line(self._rows[k]) for k in self._order if k in self._rows]
        if not self._cursor_hidden:
            self._write(_HIDE_CURSOR)
            self._cursor_hidden = True
        out = ""
        if self._printed:
            out += _UP.format(self._printed)  # 光标上移回活动区首行
        for line in lines:
            out += _EL + line + "\n"
        stale = self._printed - len(lines)
        if stale > 0:
            # 清掉本次比上次少的行，再把光标移回最后一条活动行之后，
            # 保证下次 _UP 仍从活动区首行算起（不累积偏移）。
            out += "".join(_EL + "\n" for _ in range(stale))
            out += _UP.format(stale)
        self._write(out)
        self._printed = len(lines)

    def _clear(self) -> None:
        """退出活动区：清掉已绘制的行，恢复光标显示。"""
        if not self._tty:
            return
        if self._printed:
            self._write(_UP.format(self._printed) + "".join(_EL + "\n" for _ in range(self._printed)))
            self._printed = 0
        if self._cursor_hidden:
            self._write(_SHOW_CURSOR)
            self._cursor_hidden = False

    def _put(self, key: str, data) -> AccountLine:
        row = _coerce(data)
        if key not in self._rows:
            self._order.append(key)
        self._rows[key] = row
        return row

    # ---------- 对外接口（runner 调用） ----------
    # 终端只显示「当前正在并行运行」的账号；完成/失败/跳过的一律移出活动区。
    # 逐个账号的明细写入结果文件，屏幕只在结束时输出一行总数汇总。
    def start(self, key: str, data) -> None:
        with self._lock:
            self._put(key, data)
            self._redraw(force=True)

    def update(self, key: str, data) -> None:
        with self._lock:
            if key not in self._rows:
                return  # 不在活动区里的账号不显示
            self._put(key, data)
            if self._tty:
                self._redraw()
            else:
                # 非 TTY（管道/日志）无法原地刷新：用 \r 覆盖同一物理行，
                # 采样显示当前进度，绝不往下堆。
                row = self._rows[key]
                self._write("\r" + _EL + self._line(row).replace("\n", " "))

    def finish(self, key: str, data) -> None:
        """账号结束：移出活动区；明细交给结果文件，不在屏幕打印。"""
        with self._lock:
            self._rows.pop(key, None)
            if key in self._order:
                self._order.remove(key)
            self._redraw(force=True)

    def notice(self, text: str) -> None:
        """临时脱离活动区打印一行提示，随后重绘活动区。"""
        with self._lock:
            self._clear()
            self._write(text + "\n")
            self._redraw(force=True)

    def summary(self, text: str) -> None:
        with self._lock:
            self._clear()
            if self._tty:
                self._write("\033[96m" + text + _RESET + "\n")
            else:
                self._write("\r" + _EL + text + "\n")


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
        type=float, default=3.0, help="心跳间隔秒数（默认 %(default)s，与步长保持 1:1 最安全）",
    )
    parser.add_argument(
        "-t", "--step", "--步长", dest="step", metavar="N",
        type=int, default=3, help="每次心跳的 studyTime 增量（默认 %(default)s，与间隔 1:1）",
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
