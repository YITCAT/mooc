"""Rich 终端展示层。

启动横幅、活动进度面板、结束汇总仪表盘、统计表格、账号列表。
非 TTY（重定向/管道）自动降级为纯文本，不写控制字符。
"""

from __future__ import annotations

import threading
from typing import Dict, Iterable, List, Optional

from rich.console import Console as RichConsole
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__
from .models import AccountLine

_STATUS_STYLE = {
    "刷课中": "cyan", "完成": "green", "失败": "red",
    "跳过": "yellow", "密码错": "red", "已中断": "yellow", "等待": "white",
}
_STATUS_ICON = {
    "刷课中": "▶", "完成": "✔", "失败": "✘",
    "跳过": "▸", "密码错": "!", "已中断": "■", "等待": "·",
}


def banner(console: RichConsole, platform_label: str, username: str,
           workers_note: str = "串行", data_file: str = "") -> None:
    """启动横幅（简短，无动画）。"""
    info = Table.grid(padding=(0, 1))
    info.add_column(style="bold cyan", justify="right")
    info.add_column()
    info.add_row("平台", platform_label)
    info.add_row("账号", username or "(未配置)")
    info.add_row("模式", workers_note)
    if data_file:
        info.add_row("数据", data_file)
    console.print(Panel(
        info,
        title=f"[bold magenta]YITCAT[/]  v{__version__}  ·  刷课助手",
        subtitle="面向个人 · 多平台适配",
        border_style="cyan",
        expand=False,
    ))


class Console:
    """活动面板：引擎调用 start/update/finish/notice/summary。"""

    def __init__(self, console: Optional[RichConsole] = None) -> None:
        self.console = console or RichConsole()
        self._tty = self.console.is_terminal
        self._lock = threading.RLock()
        self._order: List[str] = []
        self._rows: Dict[str, AccountLine] = {}
        self._live: Optional[Live] = None

    # ------------------------------------------------------------------ #
    def _build_table(self) -> Table:
        table = Table(show_header=True, header_style="bold cyan", box=None, pad_edge=False)
        table.add_column("状态", width=8)
        table.add_column("账号", ratio=1)
        table.add_column("说明", ratio=2)
        for key in self._order:
            row = self._rows.get(key)
            if row is None:
                continue
            style = _STATUS_STYLE.get(row.status, "white")
            icon = _STATUS_ICON.get(row.status, "?")
            table.add_row(
                Text(f"{icon} {row.status}", style=style),
                Text(row.name or row.username, style="bold"),
                Text(row.detail, style="dim"),
            )
        return table

    def _render_locked(self):
        return self._build_table()

    def _render(self):
        with self._lock:
            return self._render_locked()

    # ------------------------------------------------------------------ #
    def start(self, key: str, data: AccountLine) -> None:
        with self._lock:
            if key not in self._rows:
                self._order.append(key)
            self._rows[key] = data
            if self._live is None and self._tty:
                self._live = Live(self._render(), console=self.console,
                                  refresh_per_second=10, auto_refresh=True,
                                  transient=False)
                self._live.start()
            elif self._live is not None:
                self._live.update(self._render_locked(), refresh=True)

    def update(self, key: str, data: AccountLine) -> None:
        with self._lock:
            if key not in self._rows:
                return
            self._rows[key] = data
            if self._live is not None:
                self._live.update(self._render_locked(), refresh=True)
            elif not self._tty:
                self.console.print(f"[{data.status}] {data.name} {data.detail}")

    def finish(self, key: str, data: AccountLine) -> None:
        with self._lock:
            self._rows.pop(key, None)
            if key in self._order:
                self._order.remove(key)
            if self._live is not None:
                self._live.update(self._render_locked(), refresh=True)
            elif not self._tty:
                self.console.print(f"[{data.status}] {data.name} {data.detail}")

    def notice(self, text: str) -> None:
        with self._lock:
            if self._live is not None:
                self._live.stop()
                self._live = None
            self.console.print(f"[yellow]{text}[/]")
            if self._tty and self._order:
                self._live = Live(self._render_locked(), console=self.console,
                                  refresh_per_second=10, auto_refresh=True)
                self._live.start()

    def stop(self) -> None:
        with self._lock:
            if self._live is not None:
                self._live.stop()
                self._live = None

    def summary(self, status_counts: Dict[str, int], total: int,
                data_file: str, interrupted: bool = False,
                elapsed: float = 0.0) -> None:
        self.stop()
        grid = Table.grid(padding=(0, 1))
        grid.add_column(style="bold cyan", justify="right")
        grid.add_column()
        grid.add_row("结果", "  ".join(
            f"{k}={v}" for k, v in sorted(status_counts.items())
        ))
        grid.add_row("节点", f"{total} 个")
        grid.add_row("耗时", f"{elapsed:.0f} 秒")
        grid.add_row("数据", data_file)
        if interrupted:
            grid.add_row("状态", "[yellow]已中断（下次继续）[/]")
        self.console.print(Panel(
            grid, title="[bold green]运行汇总[/]", border_style="green", expand=False
        ))


def print_stats(console: RichConsole, status_counts: Dict[str, int],
                rows: Iterable[dict], platform: str = "",
                run_id: int = 0) -> None:
    """统计表格：状态计数 + 最近一轮结果明细。"""
    if not status_counts:
        console.print("[yellow]暂无运行记录[/]")
        return

    table = Table(title=f"状态统计（平台 {platform or '全部'} · 第 {run_id} 轮）",
                  header_style="bold cyan")
    table.add_column("状态")
    table.add_column("数量", justify="right")
    for status, count in sorted(status_counts.items()):
        table.add_row(status, str(count))
    console.print(table)

    detail = Table(title="最近结果", header_style="bold cyan")
    detail.add_column("账号")
    detail.add_column("状态")
    detail.add_column("节点")
    detail.add_column("说明")
    for row in rows:
        stats = row.get("stats") or {}
        detail.add_row(
            str(row.get("username", "")),
            str(row.get("status", "")),
            f"{stats.get('finished', 0)}/{stats.get('nodes', 0)}",
            str(row.get("message", "")),
        )
    console.print(detail)


__all__ = ["Console", "banner", "print_stats"]
