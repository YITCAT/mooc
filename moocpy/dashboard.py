"""终端实时面板：每个并发账号两行（进度 + 最新日志）。

tqdm 只能单行展示，无法做到“每个账号一段、下面跟一行实时日志”，
所以这里用 ANSI 光标控制实现一个轻量面板：

    ● [20260021142] 《生成式人工智能前沿导论》  ▕█████░░░░░░░░░░▏  35%
      ↳ 17:53:03 1.1大模型是什么[nodeId=604], 提交学时成功!, 当前进度: 15%

只在终端（TTY）下启用；重定向到文件或管道时自动关闭，退回普通日志。
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

_DETAIL_RE = re.compile(r"\[TID=[^\]]+\]\[([^\]]+)\]\s*(.*)")
_PERCENT_RE = re.compile(r"当前进度:\s*(\d+)%")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

_BAR_WIDTH = 14
_RESET = "\033[0m"

# 状态 -> (图标, ANSI 颜色)
_STATUS_STYLE = {
    "running": ("●", "96"),  # 青色
    "done": ("✓", "92"),     # 绿色
    "failed": ("✗", "91"),   # 红色
    "skipped": ("–", "93"),  # 黄色
}

_active_dashboard: Optional["Dashboard"] = None
_active_lock = threading.Lock()


@dataclass
class _Slot:
    username: str
    course: str = ""
    percent: int = 0
    detail: str = ""
    detail_time: str = field(default_factory=lambda: time.strftime("%H:%M:%S"))
    status: str = "running"  # running / done / skipped / failed
    updated: float = field(default_factory=time.monotonic)


class Dashboard:
    """固定显示 N 个并发账号，每个账号占用两行。"""

    def __init__(self, max_slots: int, stream: Any = None, enabled: Optional[bool] = None):
        global _active_dashboard

        self.max_slots = max(1, max_slots)
        self._stream = stream or sys.stderr
        self.enabled = (
            self._stream.isatty() if enabled is None else bool(enabled)
        )
        self.use_color = (
            self.enabled
            and not os.environ.get("NO_COLOR")
            and os.environ.get("TERM", "") != "dumb"
        )
        self._slots: Dict[str, _Slot] = {}
        self._running: Dict[str, int] = {}
        self._drawn_lines = 0
        self._closed = False
        self._lock = threading.RLock()

        if self.enabled:
            with _active_lock:
                _active_dashboard = self
            self._write("\033[?25l")  # 隐藏光标，避免闪烁

    # ------------------------------------------------------------------ #
    # 事件
    # ------------------------------------------------------------------ #
    def start_task(self, username: str, course: str, percent: float = 0.0) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._ensure_capacity(username)
            slot = self._slots.get(username)
            if slot is None:
                slot = _Slot(username=username)
                self._slots[username] = slot
            slot.course = course
            slot.percent = max(0, min(100, int(percent)))
            slot.status = "running"
            slot.updated = time.monotonic()
            self._running[username] = self._running.get(username, 0) + 1
            self._render()

    def finish_task(self, username: str, status: str, message: str = "") -> None:
        if not self.enabled:
            return
        with self._lock:
            slot = self._slots.get(username)
            if slot is None:
                return
            remaining = self._running.get(username, 0) - 1
            if remaining > 0:
                self._running[username] = remaining
                return
            self._running.pop(username, None)
            slot.status = status
            if status == "done":
                slot.percent = 100
            if message:
                slot.detail = message
                slot.detail_time = time.strftime("%H:%M:%S")
            slot.updated = time.monotonic()
            self._render()

    def handle_log(self, message: str) -> bool:
        """接收日志；识别 `[TID=x][学号] ...` 并刷新对应账号。"""
        if not self.enabled:
            return False
        match = _DETAIL_RE.search(message)
        if not match:
            return False
        username, detail = match.group(1), match.group(2).strip()
        with self._lock:
            slot = self._slots.get(username)
            if slot is None:
                return False
            slot.detail = detail
            slot.detail_time = time.strftime("%H:%M:%S")
            slot.updated = time.monotonic()
            percent = _PERCENT_RE.search(detail)
            if percent:
                slot.percent = max(0, min(100, int(percent.group(1))))
            if slot.status != "running":
                slot.status = "running"
            self._render()
        return True

    def clear(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._slots.clear()
            self._running.clear()
            self._render()

    def close(self) -> None:
        global _active_dashboard

        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._erase()
            if self.enabled:
                self._write("\033[?25h")  # 恢复光标
        with _active_lock:
            if _active_dashboard is self:
                _active_dashboard = None

    # ------------------------------------------------------------------ #
    # 输出
    # ------------------------------------------------------------------ #
    def write_line(self, message: str) -> None:
        """在面板上方输出一行，避免日志把面板冲乱。"""
        with self._lock:
            if not self.enabled:
                print(message, flush=True)
                return
            self._erase()
            self._write("\033[K" + _fit(message, self._width()) + "\n")
            self._render()

    # ------------------------------------------------------------------ #
    # 渲染
    # ------------------------------------------------------------------ #
    def _ensure_capacity(self, username: str) -> None:
        if username in self._slots:
            return
        while len(self._slots) >= self.max_slots:
            finished = [
                name
                for name, slot in self._slots.items()
                if self._running.get(name, 0) <= 0
            ]
            if not finished:
                return  # 都在跑，宁可多显示一行也不丢账号
            victim = min(finished, key=lambda name: self._slots[name].updated)
            self._slots.pop(victim, None)
            self._running.pop(victim, None)

    def _render(self) -> None:
        if not self.enabled or self._closed:
            return
        lines: List[str] = []
        width = self._width()
        for slot in self._slots.values():
            lines.append(self._format_header(slot, width))
            lines.append(self._format_detail(slot, width))

        buffer: List[str] = []
        if self._drawn_lines:
            buffer.append(f"\033[{self._drawn_lines}A")
        for line in lines:
            buffer.append("\033[K" + line + "\n")
        extra = self._drawn_lines - len(lines)
        if extra > 0:
            buffer.extend("\033[K\n" for _ in range(extra))
            buffer.append(f"\033[{extra}A")

        self._write("".join(buffer))
        self._drawn_lines = len(lines)

    def _format_header(self, slot: _Slot, width: int) -> str:
        percent = max(0, min(100, slot.percent))
        filled = int(_BAR_WIDTH * percent / 100)
        empty = _BAR_WIDTH - filled
        icon, color = _STATUS_STYLE.get(slot.status, _STATUS_STYLE["running"])

        bar_plain = f"▕{'█' * filled}{'░' * empty}▏"
        percent_text = f"{percent:3d}%"
        icon_part = f"{icon} "
        right_plain = f"{bar_plain} {percent_text}"

        user = f"[{slot.username}]"
        course = slot.course or "等待课程"
        left_budget = max(
            8, width - _display_width(icon_part) - _display_width(right_plain) - 1
        )
        course_budget = max(4, left_budget - _display_width(user) - 3)
        course_disp = _fit(f"《{course}》", course_budget)
        left_plain = f"{user} {course_disp}"
        pad = max(0, left_budget - _display_width(left_plain))

        bar_styled = (
            "▕"
            + _style("█" * filled, color, self.use_color)
            + _style("░" * empty, "2", self.use_color)
            + "▏"
        )
        return (
            _style(icon, color, self.use_color)
            + " "
            + _style(user, "1;96", self.use_color)
            + " "
            + course_disp
            + " " * pad
            + bar_styled
            + " "
            + _style(percent_text, f"1;{color}", self.use_color)
        )

    def _format_detail(self, slot: _Slot, width: int) -> str:
        detail = slot.detail or "等待心跳..."
        prefix = "  ↳ "
        stamp = slot.detail_time
        body_budget = max(
            6, width - _display_width(prefix) - _display_width(stamp) - 1
        )
        body = _fit(detail, body_budget)
        if self.use_color:
            return _style(prefix, "2", True) + _style(stamp, "2", True) + " " + body
        return f"{prefix}{stamp} {body}"

    def _erase(self) -> None:
        if not self._drawn_lines:
            return
        buffer = [f"\033[{self._drawn_lines}A"]
        buffer.extend("\033[K\n" for _ in range(self._drawn_lines))
        buffer.append(f"\033[{self._drawn_lines}A")
        self._write("".join(buffer))
        self._drawn_lines = 0

    def _width(self) -> int:
        try:
            columns = shutil.get_terminal_size((100, 24)).columns
        except OSError:
            columns = 100
        return max(30, columns - 2)

    def _write(self, text: str) -> None:
        try:
            self._stream.write(text)
            self._stream.flush()
        except (OSError, ValueError):
            self.enabled = False


def _char_width(char: str) -> int:
    return 2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _display_width(text: str) -> int:
    """终端显示宽度，中文按 2 列计算，忽略 ANSI 颜色码。"""
    return sum(_char_width(char) for char in _strip_ansi(text))


def _style(text: str, code: str, enabled: bool) -> str:
    """给文本上色；text 为空或未启用颜色时原样返回。"""
    if not text or not enabled:
        return text
    return f"\033[{code}m{text}{_RESET}"


def _fit(text: str, width: int) -> str:
    """按终端显示宽度截断，中文按 2 列计算；截断时保留一个 `…`。"""
    if _display_width(text) <= width:
        return text
    if width <= 0:
        return ""
    shown = 0
    result: List[str] = []
    for char in text:
        char_width = _char_width(char)
        if shown + char_width > width - 1:
            break
        result.append(char)
        shown += char_width
    return "".join(result) + "…"


def write_line(message: str) -> None:
    """在活动面板上方输出一行；没有面板时等价于普通打印。"""
    with _active_lock:
        dashboard = _active_dashboard
    if dashboard is not None and dashboard.enabled:
        dashboard.write_line(message)
    else:
        print(message, flush=True)


__all__ = ["Dashboard", "write_line"]
