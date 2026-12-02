"""命令行入口 + 终端显示（tqdm 总进度条 + 密集短行 + ANSI 原地刷新）。

- 顶部一条 tqdm 总进度条（已完成账号数 / 总数，只显示人数和百分比）。
- 下面把正在并行的账号打包成「每行 2-3 人」的紧凑短行，
  每人显示：状态图标 + 姓名 + 当前节点真实百分比 + 节点 x/y，完成即消失。
- 绘制由本模块用 ANSI 光标上移 + 清行统一完成，在 VS Code 等集成终端里
  也能保证「原位置刷新」。
- 输出被重定向（非 TTY）时自动降级为普通日志，不写任何控制字符。
"""

from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import sys
import threading
import time
import unicodedata
from typing import Dict, List, Optional, Union

from tqdm import tqdm as _Tqdm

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


# 状态 → tqdm 颜色（tqdm.Bar.COLOURS 支持的名字）
# 状态 → ANSI 颜色（直接写终端，不依赖 tqdm 的 8 色调色板）
_STATUS_ANSI = {
    "等待": "\033[37m",     # 白
    "刷课中": "\033[96m",   # 青
    "完成": "\033[92m",     # 绿
    "跳过": "\033[93m",     # 黄
    "失败": "\033[91m",     # 红
    "密码错": "\033[91m",   # 红
    "已中断": "\033[93m",   # 黄
}
STATUS_ICON = {
    "等待": "[.]",
    "刷课中": "[>]",
    "完成": "[v]",
    "跳过": "[-]",
    "失败": "[x]",
    "密码错": "[!]",
}
# tqdm 总进度条用 "-=" 得到彩色虚线，且全是 GBK 可编码的 ASCII 字符。
_BAR_CHARSET = "-="
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_NODES_RE = re.compile(r"(?:节点\s*)?(\d+)\s*/\s*(\d+)\s*(?:节点)?")
_RETRY_RE = re.compile(r"重试\s*(\d+)\s*次")
_NODE_NAME_RE = re.compile(r"\[([^\]]+)\]")
_ANSI_RE = re.compile(r"\033\[[0-9;?]*[ -/]*[@-~]")

# ANSI 光标控制（严格原地刷新）
_EL = "\033[K"
_UP = "\033[{}A"
_HIDE_CURSOR = "\033[?25l"
_SHOW_CURSOR = "\033[?25h"
_BOLD = "\033[1m"
_WHITE = "\033[97m"
_RESET = "\033[0m"

# YITCAT 大字（pyfiglet standard 字体，逐行喷出、逐字母弹出）
_YITCAT_ART = [
    r"__   _____ _____ ____    _  _____",
    r"\ \ / /_ _|_   _/ ___|  / \|_   _|",
    r" \ V / | |  | || |     / _ \ | |",
    r"  | |  | |  | || |___ / ___ \| |",
    r"  |_| |___| |_| \____/_/   \_\__|",
]


def _display_width(text: str) -> int:
    """显示宽度：中文/全角字符占 2 列，其余占 1 列（忽略 ANSI 转义）。"""
    return sum(
        2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        for ch in _ANSI_RE.sub("", text)
    )


def _truncate_width(text: str, limit: int) -> str:
    """按显示宽度截断文本：ANSI 转义序列宽度算 0 且原样保留，不切断颜色。"""
    out = ""
    used = 0
    i = 0
    while i < len(text):
        match = _ANSI_RE.match(text, i)
        if match:
            out += match.group(0)
            i = match.end()
            continue
        ch = text[i]
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if used + w > limit:
            break
        out += ch
        used += w
        i += 1
    return out


def _rgb(color: str) -> str:
    return f"\033[38;2;{color[0]};{color[1]};{color[2]}m"


def _rainbow(t: float) -> tuple[int, int, int]:
    """HSV 彩虹：t∈[0,1] 映射到 RGB。"""
    h = (t * 6.0) % 6.0
    i = int(h)
    f = h - i
    table = ((255, int(255 * f), 0), (int(255 * (1 - f)), 255, 0),
             (0, 255, int(255 * f)), (0, int(255 * (1 - f)), 255),
             (int(255 * f), 0, 255), (255, 0, int(255 * (1 - f))))
    return table[i % 6]


def _cyan_blue(t: float) -> tuple[int, int, int]:
    """启动动画的青蓝渐变：从亮青到深蓝。"""
    return (int(40 * t), int(255 - 165 * t), 255)


def play_startup_animation(stream=None, version: str = __version__, duration: float = 2.0) -> None:
    """播放 YITCAT 启动动画：ASCII 大字逐行喷出、逐字母弹出 + 轻微抖动，青蓝渐变。

    全程不可跳过；播完保留画面，后续进度自然显示在下方。非 TTY（重定向/管道）
    退化为静态大字，避免把 ANSI 控制序列写进日志文件。
    """
    stream = stream or sys.stdout

    def w(text: str) -> None:
        stream.write(text)
        stream.flush()

    rows = _YITCAT_ART
    if not getattr(stream, "isatty", lambda: False)():
        for line in rows:
            w(line + "\n")
        w(f"  YITCAT  v{version}  Author: Jay\n\n")
        return

    w(_HIDE_CURSOR)
    total_chars = sum(1 for row in rows for ch in row if ch != " ")
    # 每个字符 2 帧（弹出 + 落定）；末尾留 0.05s 收尾，总时长贴合 duration
    frames = max(total_chars * 2, 1)
    step = max(0.002, (max(duration, 0.2) - 0.05) / frames)
    revealed = ["" for _ in rows]
    drawn = False

    def draw(highlight: tuple[int, int] | None = None, shift: int = 0) -> None:
        nonlocal drawn
        out = _UP.format(len(rows)) if drawn else ""
        for ri, line in enumerate(revealed):
            color = _rgb(_cyan_blue(ri / max(len(rows) - 1, 1)))
            body = line
            if highlight and highlight[0] == ri and line:
                pos = min(highlight[1], len(line) - 1)
                body = (line[:pos] + _BOLD + _WHITE + line[pos] + _RESET
                        + color + line[pos + 1:])
            out += _EL + (" " * shift) + color + body + _RESET + "\n"
        w(out)
        drawn = True

    for row_index, row in enumerate(rows):
        for ch in row:
            revealed[row_index] += ch
            if ch == " ":
                continue
            pos = len(revealed[row_index]) - 1
            # 弹出：最新字母加粗高亮，整行轻微右移 1 列（抖动）
            draw((row_index, pos), shift=1)
            time.sleep(step)
            draw((row_index, pos), shift=0)
            time.sleep(step)

    draw()  # 落定：取消全部高亮
    w(_EL)
    w(_rgb(_cyan_blue(0.0)) + f"  YITCAT  v{version}" + _RESET + "\n")
    w(_rgb(_cyan_blue(0.5)) + "  Author: Jay" + _RESET + "\n\n")
    w(_SHOW_CURSOR)
    # 动画画面保留在屏幕上，不清除、不回卷，进度直接显示在下方。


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


class _Bar(_Tqdm):
    """tqdm 子类：负责计数、速率、ETA 与格式化，但不自己写终端。

    真正的绘制交给 Console._redraw，用 ANSI 光标上移 + 清行统一完成，
    避免 tqdm 自带的 moveto 在部分集成终端里错位。
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("file", io.StringIO())  # 丢弃 tqdm 自己的输出
        kwargs.setdefault("leave", False)
        super().__init__(**kwargs)

    def display(self, msg=None, pos=None):  # noqa: D102 - 故意不写终端
        return True


class Console:
    """tqdm 总进度条 + 密集短行 + ANSI 严格原地刷新。

    - 顶部一条总进度条（已完成账号数 / 总数）。
    - 下面把正在并行的账号打包成「每行 2-3 人」的紧凑短行，
      每人显示：状态图标 + 姓名 + 百分比 + 节点 x/y，完成即移出。
    - 刷新速率、真实进度、速率/ETA 全部来自服务端真值，不本地估算。
    - 非 TTY 自动降级为普通日志：不输出任何 ANSI 控制字符。
    """

    # 一行放几个账号（终端宽度不足时自动降为 1）
    _PER_LINE = 3
    _MIN_CELL = 28

    def __init__(self, stream=None, total: int = 0, mininterval: float = 1.0) -> None:
        self._stream = stream or sys.stdout
        self._tty = getattr(self._stream, "isatty", lambda: False)()
        self._lock = threading.RLock()
        self._order: List[str] = []
        self._rows: Dict[str, AccountLine] = {}
        self._printed = 0  # 当前屏幕上活动区占用的行数
        self._cursor_hidden = False
        self._mininterval = max(0.0, float(mininterval))
        self._last_render = 0.0
        self._overall_total = max(0, int(total))
        self._overall: Optional[_Bar] = None
        self._done_count = 0
        self._final_counts: Dict[str, int] = {}
        if self._overall_total:
            # 总进度条：自定义格式，只显示人数和百分比，去掉速率与 ETA。
            self._overall = _Bar(
                total=self._overall_total, unit="人", desc="总进度", colour="green",
                ascii=_BAR_CHARSET, mininterval=self._mininterval,
                ncols=self._width(), miniters=1,
                bar_format="{desc}: {n_fmt}/{total_fmt} |{bar}| {percentage:3.0f}%",
            )

    # ---------- 基础输出 ----------
    def _write(self, text: str) -> None:
        self._stream.write(text)
        self._stream.flush()

    def _log_line(self, text: str) -> None:
        """非 TTY 下覆盖当前物理行（用空格擦除，绝不用 ANSI 控制字符）。"""
        self._write("\r" + " " * self._width() + "\r" + text.replace("\n", " "))

    @staticmethod
    def _width() -> int:
        try:
            return shutil.get_terminal_size((100, 24)).columns
        except Exception:
            return 100

    @staticmethod
    def _percent(detail: str) -> Optional[float]:
        match = _PCT_RE.search(detail)
        return max(0.0, min(100.0, float(match.group(1)))) if match else None

    @staticmethod
    def _nodes(detail: str) -> str:
        match = _NODES_RE.search(detail)
        return f"{match.group(1)}/{match.group(2)}" if match else ""

    @staticmethod
    def _cell_text(row: AccountLine) -> str:
        """一个账号的紧凑短行：图标 姓名 百分比 节点x/y。不含学号/速率/ETA。"""
        icon = STATUS_ICON.get(row.status, "[?]")
        name = row.name or row.username
        detail = row.detail.strip()
        pct = Console._percent(detail)
        nodes = Console._nodes(detail)
        parts = [icon, name]
        if pct is not None:
            parts.append(f"{pct:.0f}%")
        if nodes:
            parts.append(f"节点{nodes}")
        elif not parts[1:]:
            # 登录中等没有百分比/节点的阶段，给出简要说明
            clean = _PCT_RE.sub("", detail).strip()
            if clean:
                parts.append(clean[:10])
        return " ".join(parts)

    def _cell(self, row: AccountLine) -> str:
        text = self._cell_text(row)
        # 按「显示列」而非字符数填充：中文是宽字符，一个顶两列，
        # 否则 3 个 cell 会超出终端宽度导致自动换行、光标上移错位、行数越来越多。
        cell = _truncate_width(text, self._MIN_CELL)
        pad = self._MIN_CELL - _display_width(cell)
        if pad > 0:
            cell = cell + " " * pad
        if not self._tty:
            return cell
        color = _STATUS_ANSI.get(row.status, "\033[96m")
        # 只给非空内容着色，保留右侧空格对齐
        stripped = cell.rstrip()
        return color + stripped + _RESET + " " * (len(cell) - len(stripped))

    def _overall_text(self) -> str:
        """总进度：只显示人数与百分比，速率/ETA 一律不显示。"""
        total = max(self._overall_total, 1)
        pct = self._done_count / total * 100.0
        text = f"总进度 {self._done_count}/{self._overall_total} ({pct:.0f}%)"
        color = "\033[92m" if self._tty else ""
        return (color + text + _RESET) if color else text

    def _redraw(self, force: bool = False) -> None:
        if not self._tty:
            return
        now = time.monotonic()
        if not force and now - self._last_render < self._mininterval:
            return
        self._last_render = now
        # 把活动账号打包成每行 _PER_LINE 个，宽度不足时自动降为 1。
        # 每行 3 人需要 3*28 + 2 个 " | " = 90 显示列，低于此宽度自动降为 1 人/行。
        per_line = self._PER_LINE if self._width() >= self._MIN_CELL * self._PER_LINE + 6 else 1
        order = list(self._order)
        lines: List[str] = []
        if self._overall is not None:
            self._overall.n = self._done_count
            # tqdm 用 len() 算宽度，中文「总进度」多占 3 列 → 按多出的显示宽度收紧 ncols
            extra = _display_width(self._overall.desc) - len(self._overall.desc)
            self._overall.ncols = max(20, self._width() - extra)
            lines.append(_truncate_width(str(self._overall).replace("\n", " "), self._width()))
        else:
            lines.append(self._overall_text())
        for i in range(0, len(order), per_line):
            chunk = order[i:i + per_line]
            lines.append(" | ".join(self._cell(self._rows[k]) for k in chunk if k in self._rows))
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

    def _put(self, key: str, data) -> None:
        row = _coerce(data)
        if key not in self._rows:
            self._order.append(key)
        self._rows[key] = row

    # ---------- 对外接口（runner 调用） ----------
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
                # 非 TTY 保持原有日志格式：每个账号结束时留一行，进度采样覆盖同一物理行。
                self._log_line(f"[{data.status}] {data.username} {data.name} {data.detail}")

    def set_initial_done(self, n: int) -> None:
        """断点续传已完成的账号：开局就计入总进度，否则总数永远到不了 100%。"""
        with self._lock:
            self._done_count = max(0, min(int(n), self._overall_total))
            if self._overall is not None:
                self._overall.n = self._done_count
            self._redraw(force=True)

    def finish(self, key: str, data) -> None:
        """账号结束：移出活动区；明细交给结果文件，屏幕不留痕。"""
        with self._lock:
            row = _coerce(data)
            if self._done_count < self._overall_total:
                self._done_count += 1
            self._final_counts[row.status] = self._final_counts.get(row.status, 0) + 1
            self._rows.pop(key, None)
            if key in self._order:
                self._order.remove(key)
            if self._tty:
                self._redraw(force=True)
            else:
                self._write(f"[{row.status}] {row.username} {row.name} {row.detail}\n")

    def notice(self, text: str) -> None:
        """临时脱离活动区打印一行提示，随后重绘活动区。"""
        with self._lock:
            self._clear()
            self._write(text + "\n")
            if self._tty:
                self._redraw(force=True)

    def summary(self, text: str) -> None:
        with self._lock:
            self._clear()
            if self._tty:
                self._write("\033[96m" + text + _RESET + "\n")
            else:
                self._log_line(text + "\n")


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
        default=0, help="并行账号数（默认自动，最多 32；账号内始终单线程）",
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
        type=float, default=10.0, help="心跳间隔秒数（默认 %(default)s，与步长保持 1:1 最安全）",
    )
    parser.add_argument(
        "-t", "--step", "--步长", dest="step", metavar="N",
        type=int, default=10, help="每次心跳的 studyTime 增量（默认 %(default)s，与间隔 1:1）",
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
    # 启动动画：读账号表之前播放，保留画面，进度显示在下方
    try:
        play_startup_animation()
    except KeyboardInterrupt:
        print()
        return 130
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
    # 总进度条以账号总数为分母；每账号一条 tqdm 进度条，刷新间隔 1 秒。
    console = Console(total=len(accounts), mininterval=1.0)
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


__all__ = ["Console", "AccountLine", "build_parser", "main", "play_startup_animation"]
