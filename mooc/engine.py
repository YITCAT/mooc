"""串行刷课引擎。

面向个人：一次只跑一个平台、一个账号；账号内课程和节点全部串行。
引擎依赖 PlatformAdapter 协议，不关心具体平台；进度走服务端真值，
断点记录写 Store；Ctrl+C 安全中断并保存进度。
"""

from __future__ import annotations

import signal
import threading
import time
from typing import Callable, Dict, Optional

from . import platforms
from .errors import ApiError, InvalidCredentialsError, MoocError, NetworkError
from .models import Account, AccountLine, StudyStats
from .store import Store


class Engine:
    def __init__(
        self,
        platform: str,
        account: Account,
        options: dict,
        store: Store,
        console,
        stop_event: Optional[threading.Event] = None,
        dry_run: bool = False,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.platform = platform
        self.account = account
        self.options = options
        self.store = store
        self.console = console
        self.stop_event = stop_event or threading.Event()
        self.dry_run = dry_run
        self._log = log or (lambda msg: None)
        self.interrupted = False
        self.result: dict = {}
        self.run_id = 0

    # ------------------------------------------------------------------ #
    def _emit(self, status: str, detail: str) -> None:
        line = AccountLine(
            username=self.account.username,
            name=self.account.name or self.account.username,
            status=status,
            detail=detail,
        )
        self.console.update(self.platform, line)

    def request_stop(self) -> None:
        self.stop_event.set()

    def _install_signal_handler(self):
        if threading.current_thread() is not threading.main_thread():
            return None

        def handler(signum, frame):
            if self.stop_event.is_set():
                self.console.notice("再次收到 Ctrl+C，强制退出")
                raise SystemExit(130)
            self.interrupted = True
            self.stop_event.set()
            self.console.notice("收到 Ctrl+C，正在安全停止并保存进度…（再按一次强制退出）")

        try:
            return signal.signal(signal.SIGINT, handler)
        except (ValueError, OSError):
            return None

    # ------------------------------------------------------------------ #
    def run(self) -> dict:
        # 把中断事件传给适配器，节点内的心跳等待也能立刻响应 Ctrl+C
        options = dict(self.options)
        options["stop_event"] = self.stop_event
        adapter = platforms.create(self.platform, self.account, options)
        old_handler = self._install_signal_handler()
        # 先注册活动行，Console.update() 才会真正渲染（否则中间状态全被丢弃）
        self.console.start(self.platform, AccountLine(
            username=self.account.username,
            name=self.account.name or self.account.username,
            status="刷课中", detail="启动",
        ))
        # 试运行不写数据库，避免污染统计
        if not self.dry_run:
            self.run_id = self.store.start_run(self.platform)
        stats = StudyStats()
        status = "done"
        message = ""
        started = time.monotonic()
        try:
            if self.dry_run:
                status = "skipped"
                message = "试运行，未登录未刷课"
                self._emit("跳过", message)
                return self._finalize(status, message, stats, started)

            self._emit("刷课中", "登录中")
            adapter.login()

            self._emit("刷课中", "拉取课程")
            courses = adapter.get_courses()
            pending = [c for c in courses if not c.closed and not c.finished]
            total = len(pending)
            pending_nodes = 0

            for idx, course in enumerate(pending, 1):
                if self.stop_event.is_set():
                    break
                self._emit("刷课中", f"课程 {idx}/{total} {course.name}")
                nodes = adapter.get_nodes(course)
                for node in nodes:
                    if self.stop_event.is_set():
                        break
                    # 断点续传：TTL 内已完成的节点跳过
                    if self.store.is_done(self.platform, node.id):
                        stats.skipped += 1
                        stats.nodes += 1
                        self._log(f"[{node.name}] 已学完（断点）")
                        continue
                    stats.nodes += 1
                    already, start_time = adapter.resume_point(node)
                    if already:
                        self.store.mark_done(self.platform, node.id)
                        stats.finished += 1
                        self._log(f"[{node.name}] 已学完（服务端）")
                        continue
                    pending_nodes += 1
                    self._emit("刷课中", f"课程 {idx}/{total} · 第 {pending_nodes} 个待刷节点 · {course.name}")
                    ok = adapter.study_node(node, start_time, log=lambda m: self._emit("刷课中", m))
                    if ok:
                        self.store.mark_done(self.platform, node.id)
                        stats.finished += 1
                    else:
                        stats.failed += 1

            if self.stop_event.is_set():
                self.interrupted = True
                status = "interrupted"
                message = "已中断（进度已保存，下次继续）"
            elif stats.failed:
                status = "failed"
                message = f"{stats.failed} 节点失败"
            else:
                status = "done"
                message = f"{stats.finished}/{stats.nodes} 节点"
        except InvalidCredentialsError as exc:
            status = "bad-login"
            message = str(exc)
            self._log(f"登录失败: {exc}")
        except (NetworkError, ApiError, MoocError) as exc:
            status = "failed"
            message = str(exc)
            self._log(f"运行失败: {exc}")
        finally:
            adapter.close()
            if old_handler is not None:
                try:
                    signal.signal(signal.SIGINT, old_handler)
                except (ValueError, OSError):
                    pass
        return self._finalize(status, message, stats, started)

    def _finalize(self, status: str, message: str, stats: StudyStats, started: float) -> dict:
        elapsed = time.monotonic() - started
        self.result = {
            "platform": self.platform,
            "username": self.account.username,
            "status": status,
            "message": message,
            "stats": stats,
            "elapsed": elapsed,
            "interrupted": self.interrupted,
        }
        # 试运行不写数据库，避免污染统计
        if not self.dry_run:
            self.store.add_result(
                self.run_id, self.platform, self.account.username,
                status, message,
                {"nodes": stats.nodes, "finished": stats.finished,
                 "skipped": stats.skipped, "failed": stats.failed},
            )
            self.store.finish_run(
                self.run_id, {status: 1}, self.interrupted
            )
        self.console.finish(self.platform, AccountLine(
            username=self.account.username,
            name=self.account.name or self.account.username,
            status=self._status_label(status),
            detail=message,
        ))
        return self.result

    @staticmethod
    def _status_label(status: str) -> str:
        return {
            "done": "完成", "failed": "失败", "skipped": "跳过",
            "bad-login": "密码错", "interrupted": "已中断",
        }.get(status, status)


__all__ = ["Engine"]
