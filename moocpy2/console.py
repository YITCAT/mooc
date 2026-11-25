"""终端显示：只把正在刷课的账号固定在屏幕上，每账号一行原地刷新。

账号完成后该行永久打印一次并退出活动区，因此屏幕上最多只有 worker 数
量级的有效行，1604 个账号也不会刷屏。非 TTY（重定向/管道）自动退化为
普通逐行日志。
"""

from __future__ import annotations

import sys
import threading
from typing import Dict, List, Optional


class Console:
    def __init__(self, stream=None) -> None:
        self.stream = stream or sys.stdout
        self._lock = threading.Lock()
        self._tty = bool(hasattr(self.stream, "isatty") and self.stream.isatty())
        self._order: List[str] = []
        self._lines: Dict[str, str] = {}
        self._rendered = 0

    def _put(self, key: str, text: str) -> None:
        if key not in self._lines:
            self._order.append(key)
        self._lines[key] = text

    def start(self, key: str, text: str) -> None:
        """账号进入活动区。"""
        with self._lock:
            self._put(key, text)
            self._redraw()

    def update(self, key: str, text: str) -> None:
        """刷新活动区中某个账号的一行。"""
        with self._lock:
            self._put(key, text)
            if not self._tty:
                print(text, file=self.stream, flush=True)
                return
            self._redraw()

    def finish(self, key: str, text: str) -> None:
        """账号完成：该行永久打印一次并移出活动区。"""
        with self._lock:
            if not self._tty:
                print(text, file=self.stream, flush=True)
                self._lines.pop(key, None)
                return
            # 清掉活动区，打印终态行，再重绘剩余活动行
            if self._rendered:
                self.stream.write("\033[A" * self._rendered)
            self.stream.write("\r\033[2K" + text + "\n")
            self._lines.pop(key, None)
            if key in self._order:
                self._order.remove(key)
            self._redraw()

    def _redraw(self) -> None:
        if not self._tty:
            return
        if self._rendered:
            self.stream.write("\033[A" * self._rendered)
        for key in self._order:
            self.stream.write("\r\033[2K" + self._lines[key] + "\n")
        self.stream.flush()
        self._rendered = len(self._order)

    def summary(self, text: str) -> None:
        with self._lock:
            if self._tty and self._rendered:
                self.stream.write("\033[A" * self._rendered)
            print(text, file=self.stream, flush=True)
            self._rendered = 0


__all__ = ["Console"]
