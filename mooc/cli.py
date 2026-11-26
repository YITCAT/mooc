"""命令行入口 + 终端显示（tqdm 进度条 + ANSI 光标控制，严格原地刷新）。

- 每个正在并行的账号一条 tqdm 进度条，完成即移出，不堆叠、不留痕。
- 顶部一条总进度条（已完成账号数 / 总数，带速率与 ETA）。
- 刷新由 tqdm 负责计数/速率/ETA，绘制由本模块用 ANSI 光标上移 + 清行统一完成，
  在 VS Code 等集成终端里也能保证「原位置刷新」。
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
_STATUS_COLOR = {
    "等待": "white",
    "刷课中": "cyan",
    "完成": "green",
    "跳过": "yellow",
    "失败": "red",
    "密码错": "red",
    "已中断": "yellow",
}
STATUS_ICON = {
    "等待": "[.]",
    "刷课中": "[>]",
    "完成": "[v]",
    "跳过": "[-]",
    "失败": "[x]",
    "密码错": "[!]",
}
# tqdm 的 ascii 字符集：charset[0] 为空心、charset[-1] 为实心。
# 用 "-=" 得到彩色虚线条 "====-----"，且全是 GBK 可编码的 ASCII 字符。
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


def _visible_len(text: str) -> int:
    """去掉 ANSI 转义后的可见宽度，用于按终端宽度安全截断。"""
    return len(_ANSI_RE.sub("", text))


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
    """tqdm 进度条 + ANSI 严格原地刷新。

    - 顶部一条总进度条，下面每个正在并行的账号一条独立 tqdm 条。
    - 账号完成/失败立即移出活动区（leave=False），明细写结果文件，屏幕不留痕。
    - 非 TTY 自动降级为普通日志：不输出任何 ANSI 控制字符。
    """

    def __init__(self, stream=None, total: int = 0, mininterval: float = 1.0) -> None:
        self._stream = stream or sys.stdout
        self._tty = getattr(self._stream, "isatty", lambda: False)()
        self._lock = threading.RLock()
        self._order: List[str] = []
        self._rows: Dict[str, AccountLine] = {}
        self._bars: Dict[str, _Bar] = {}
        self._printed = 0  # 当前屏幕上活动区占用的行数
        self._cursor_hidden = False
        self._mininterval = max(0.0, float(mininterval))
        self._overall_total = max(0, int(total))
        self._overall: Optional[_Bar] = None
        self._done_count = 0
        if self._overall_total:
            self._overall = self._new_bar(
                total=self._overall_total, unit="人", desc="总进度", colour="green"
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

    def _colour(self, row: AccountLine) -> Optional[str]:
        return _STATUS_COLOR.get(row.status, "cyan") if self._tty else None

    def _new_bar(self, *, total: int, unit: str, desc: str, colour: Optional[str]) -> _Bar:
        return _Bar(
            total=total, unit=unit, desc=desc, colour=colour,
            ascii=_BAR_CHARSET, mininterval=self._mininterval,
            ncols=self._width(), miniters=1,
        )

    @staticmethod
    def _desc(row: AccountLine) -> str:
        icon = STATUS_ICON.get(row.status, ".")
        return f"{icon}{row.username} {(row.name or row.username)}"

    @staticmethod
    def _postfix(row: AccountLine) -> str:
        """学号+姓名由 desc 承担；这里放课程/节点、重试、状态详情。"""
        detail = row.detail.strip()
        parts: List[str] = []
        node = _NODE_NAME_RE.match(detail)
        if node:
            parts.append(node.group(1))
        nodes = _NODES_RE.search(detail)
        if nodes:
            parts.append(f"节点 {nodes.group(1)}/{nodes.group(2)}")
        retry = _RETRY_RE.search(detail)
        if retry:
            parts.append(f"重试 {retry.group(1)}")
        if not parts:
            # 兜底：去掉已由进度条展示的百分比，保留简要说明（如「登录中」）
            clean = _PCT_RE.sub("", detail).strip()
            parts.append(clean[:24])
        return " ".join(p for p in parts if p)

    @staticmethod
    def _percent(detail: str) -> Optional[float]:
        match = _PCT_RE.search(detail)
        return max(0.0, min(100.0, float(match.group(1)))) if match else None

    def _row_text(self, bar: _Bar) -> str:
        """由 tqdm 生成一条完整进度条（含百分比、速率、ETA），按当前终端宽度自适应。"""
        bar.ncols = self._width()
        text = str(bar).replace("\n", " ")
        # 详情被截断时（窄终端），把重试次数拼回行尾，保证重试提示不丢。
        retry = _RETRY_RE.search(bar.postfix or "")
        if retry and "重试" not in text:
            text += f" 重试 {retry.group(1)}"
        return text

    def _redraw(self, force: bool = False) -> None:
        if not self._tty:
            return
        now = time.monotonic()
        if not force and now - self._last_render < self._mininterval:
            return
        self._last_render = now
        lines: List[str] = []
        if self._overall is not None:
            self._overall.n = self._done_count
            self._overall.ncols = self._width()
            lines.append(str(self._overall).replace("\n", " "))
        lines.extend(self._row_text(self._bars[k]) for k in self._order if k in self._bars)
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
            self._bars[key] = self._new_bar(
                total=100, unit="%", desc=self._desc(row), colour=self._colour(row)
            )
        self._rows[key] = row
        bar = self._bars[key]
        bar.desc = self._desc(row)
        bar.postfix = self._postfix(row)
        bar.colour = self._colour(row)
        pct = self._percent(row.detail)
        if pct is not None:
            target = int(round(pct))
            if target > bar.n:
                bar.update(target - int(bar.n))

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
                # 非 TTY（管道/日志）无法原地刷新：用 \r 覆盖同一物理行，
                # 采样显示当前进度，绝不往下堆。
                self._log_line(self._row_text(self._bars[key]))

    def finish(self, key: str, data) -> None:
        """账号结束：移出活动区；明细交给结果文件，屏幕不留痕。"""
        with self._lock:
            row = _coerce(data)
            if self._done_count < self._overall_total:
                self._done_count += 1
            if self._tty:
                self._rows.pop(key, None)
                if key in self._order:
                    self._order.remove(key)
                bar = self._bars.pop(key, None)
                if bar is not None:
                    bar.close()
                self._redraw(force=True)
            else:
                # 普通日志模式：每个账号结束时留一行精简记录
                bar = self._bars.pop(key, None)
                if bar is not None:
                    bar.close()
                self._rows.pop(key, None)
                if key in self._order:
                    self._order.remove(key)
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
        default=0, help="并行账号数（默认自动，最多 128；账号内始终单线程）",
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
        "-p", "--poll-every", "--查进度", dest="poll_every", metavar="N",
        type=int, default=3,
        help="每 N 次心跳查一次服务端进度，其余用估算（默认 %(default)s，降低请求量）",
    )
    parser.add_argument(
        "-j", "--jitter", "--抖动", dest="jitter", metavar="比例",
        type=float, default=0.3,
        help="心跳间隔抖动比例，平均不变（默认 %(default)s，0=关闭）",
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
        poll_every=args.poll_every,
        jitter=args.jitter,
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
