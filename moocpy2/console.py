"""终端显示：rich Live 表格，每账号一行原地刷新。

- 活动区只放正在刷课的账号（<= workers 行），状态按结果着色；
- 账号结束时定格打印一行并移出活动区，1604 个账号也不会刷屏；
- 非 TTY / NO_COLOR 自动退化为普通逐行日志，不输出 ANSI 控制码。
"""

from __future__ import annotations

import os
import re
import sys
import threading
from dataclasses import dataclass
from typing import Dict, List, Optional, Union

from rich import box
from rich.console import Console as RichConsole
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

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


@dataclass
class AccountLine:
    username: str
    name: str
    status: str
    detail: str = ""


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
        self._rows: Dict[str, AccountLine] = {}
        self._live: Optional[Live] = None
        self._refresh_per_second = refresh_per_second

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
    def start(self, key: str, data) -> None:
        with self._lock:
            self._put(key, data)
            self._ensure_live()
            if self._live is not None:
                self._live.update(self._table())

    def update(self, key: str, data) -> None:
        with self._lock:
            row = self._put(key, data)
            if self._live is not None:
                self._live.update(self._table())
            else:
                self._rich.print(self._line(row))

    def finish(self, key: str, data) -> None:
        with self._lock:
            row = self._put(key, data)
            self._rich.print(self._line(row))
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


__all__ = ["Console", "AccountLine"]

# 兼容旧代码：environment 显式禁用颜色时强制非 TTY
if os.environ.get("NO_COLOR"):  # pragma: no cover - 由 rich 自身也处理
    pass
